"""Google and Mojeek: parsing saved result pages, the walls each puts up, and
Mojeek's ALTCHA challenge, all over the scripted transport."""
import asyncio
import base64
import hashlib
import json
import re
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from app.search import client as search_client, egress
from app.search.providers import mojeek
from app.search.providers.google import GoogleProvider, parse_google_html
from app.search.providers.mojeek import MojeekProvider, parse_mojeek_html, solve_altcha

from ._support import run

FIXTURES = Path(__file__).parent / "fixtures"
GOOGLE = "https://www.google.com/search"
MOJEEK = "https://www.mojeek.com"


@pytest.fixture(autouse=True)
def _no_tokens():
    mojeek.reset_tokens()
    yield
    mojeek.reset_tokens()


def page(name):
    return (FIXTURES / name).read_text()


def html(body, status=200, headers=None):
    return lambda _req: httpx.Response(
        status, content=body.encode(), headers={"content-type": "text/html; charset=utf-8", **(headers or {})})


def search(provider, query="python asyncio TaskGroup example", recency_days=None):
    async def go():
        with egress.through(1):
            return await provider.search(search_client.get_client(), query, recency_days=recency_days,
                                         timeout=provider.timeout)
    return run(go())


def test_google_page_parses_to_unwrapped_urls_and_titles():
    hits = parse_google_html(page("google.html"))

    assert len(hits) == 8
    assert [h.rank for h in hits] == list(range(8))
    assert hits[0].url == "https://docs.python.org/3/library/asyncio-task.html"
    assert hits[0].title == "Coroutines and tasks — Python 3.15.2 documentation"
    assert hits[0].snippet.startswith("asyncio.TaskGroup.create_task() is a new alternative")
    # The date span before a snippet is not the snippet.
    assert hits[1].snippet.startswith("Examples of asyncio.TaskGroup")
    assert all(h.provider == "google" and "google.com" not in h.url for h in hits)


def test_google_search_sends_the_basic_html_query_in_order(web):
    web.on(GOOGLE, html(page("google.html")))

    res = search(GoogleProvider(), recency_days=5)

    assert res.error is None and len(res.hits) == 8
    [req] = web.requests
    assert req.headers["user-agent"] == "SAMSUNG-GT-S5230"
    params = parse_qsl(req.url.query.decode())
    assert ("tbs", "qdr:w") in params
    assert [p for p in params if p[0].startswith("adtest")] == [
        ("adtest", "on"), ("adtest-useragent", "SAMSUNG-GT-S5230"), ("adtest", "preview")]


@pytest.mark.parametrize("answer", [
    html("<html><title>Error 403 (Forbidden)!!1</title><p>403. That’s an error.</p></html>", status=403),
    html('<html><noscript><meta content="0;url=/httpservice/retry/enablejs?sei=x" http-equiv="refresh"></noscript></html>'),
    html("", status=302, headers={"location": "https://www.google.com/sorry/index?continue=x"}),
])
def test_google_walls_are_blocked(web, answer):
    web.on(GOOGLE, answer)
    web.on("https://www.google.com/sorry/", html("<html>unusual traffic</html>", status=429))

    res = search(GoogleProvider())

    assert res.hits == [] and res.error == "blocked"


def test_google_rate_limit_is_rate(web):
    web.on(GOOGLE, html("slow down", status=429))

    assert search(GoogleProvider()).error == "rate"


def test_mojeek_page_parses():
    hits = parse_mojeek_html(page("mojeek.html"))

    assert len(hits) == 8
    assert hits[0].url == "https://superfastpython.com/asyncio-taskgroup/"
    assert hits[0].title == "How to use asyncio.TaskGroup – SuperFastPython"
    assert hits[0].snippet.startswith("Python 3.11 introduce the asyncio.TaskGroup task")
    assert all(h.provider == "mojeek" for h in hits)


def fake_challenge(counter=3, cost=10):
    params = {"algorithm": "PBKDF2/SHA-256", "cost": cost, "keyLength": 32,
              "nonce": "00112233445566778899aabbccddeeff", "salt": "ffeeddccbbaa99887766554433221100"}
    key = hashlib.pbkdf2_hmac("sha256", bytes.fromhex(params["nonce"]) + counter.to_bytes(4, "big"),
                              bytes.fromhex(params["salt"]), cost, 32)
    params["keyPrefix"] = key[:16].hex()
    return {"parameters": params, "signature": "sig"}, key.hex()


def mojeek_site(web, *, results="mojeek.html"):
    challenge, key = fake_challenge()
    answers = []

    async def verify(request):
        body = (await request.aread()).decode()
        field = re.search(r'name="altcha"\r\n\r\n([^\r]*)\r\n', body).group(1)
        answers.append(json.loads(base64.b64decode(field)))
        return httpx.Response(200, json={"ok": True}, headers={"set-cookie": "chllg=tok%3D.sig; path=/"})

    def results_page(request):
        solved = "chllg=tok%3D.sig" in request.headers.get("cookie", "")
        return html(page(results if solved else "mojeek_wall.html"))(request)

    web.on(MOJEEK + "/captcha/challenge", lambda _r: httpx.Response(200, json=challenge))
    web.on(MOJEEK + "/captcha/verify", verify)
    web.on(MOJEEK + "/search", results_page)
    return answers, key


def test_mojeek_solves_the_challenge_then_searches_with_the_token(web):
    answers, key = mojeek_site(web)

    first = search(MojeekProvider(), recency_days=7)
    second = search(MojeekProvider(), query="another")

    assert first.error is None and len(first.hits) == 8
    assert second.error is None
    [answer] = answers
    assert answer["solution"]["counter"] == 3 and answer["solution"]["derivedKey"] == key
    assert answer["challenge"]["signature"] == "sig"
    # One solve serves both searches.
    assert [urlsplit(u).path for u in web.urls()] == ["/captcha/challenge", "/captcha/verify", "/search", "/search"]
    since = dict(parse_qsl(web.requests[2].url.query.decode()))["since"]
    assert re.fullmatch(r"\d{8}", since)


def test_mojeek_wall_despite_a_token_is_blocked(web):
    answers, _ = mojeek_site(web, results="mojeek_wall.html")

    res = search(MojeekProvider())

    assert res.hits == [] and res.error == "blocked"
    # The stale token is dropped and solved once more before giving up.
    assert len(answers) == 2
    assert mojeek._tokens == {}


def test_concurrent_mojeek_searches_share_a_failed_challenge_request(web):
    web.on(MOJEEK + "/captcha/challenge", lambda _r: httpx.Response(503))

    async def go():
        provider = MojeekProvider()

        async def query(text):
            return await provider.search(search_client.get_client(), text, recency_days=None, timeout=provider.timeout)

        with egress.through(1):
            results = await asyncio.gather(query("orchards"), query("gardens"))
            results.append(await query("parks"))
        assert all(result.error == "blocked" for result in results)

    run(go())
    assert len(web.requests) == 1


def test_mojeek_unsolvable_challenge_is_blocked(web):
    challenge, _ = fake_challenge(cost=10)
    challenge["parameters"]["keyPrefix"] = "00" * 16
    web.on(MOJEEK + "/captcha/challenge", lambda _r: httpx.Response(200, json=challenge))

    res = search(MojeekProvider())

    assert res.error == "blocked"
    assert all("/search" not in u for u in web.urls())


def test_altcha_solver_refuses_a_costly_challenge():
    challenge, _ = fake_challenge(cost=mojeek.MAX_COST + 1)

    assert solve_altcha(challenge["parameters"]) is None
