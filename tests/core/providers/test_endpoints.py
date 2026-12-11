"""User endpoints (app/endpoints.py, app/sources/custom_endpoint.py,
endpoint_net.py): the address and header rules, the pinned connection, who
may use an endpoint at each step of its approval and sharing, what a
borrowed request may carry, and the instance switch.
"""
import asyncio

import httpx
import pytest

import app.sources as sources
from app import endpoints
from app.config import settings
from app.search import ssrf
from app.sources import custom_endpoint, endpoint_net
from app.sources.endpoint_net import EndpointError, clean_headers, clean_url
from tests.core.helpers import quick_user

from ._support import completion

OK = [{"name": "Address", "ok": True, "detail": "Public"}]
MODELS = httpx.Response(200, json={"data": [{"id": "qwen3", "max_model_len": 40960}]})


@pytest.fixture
def on(monkeypatch):
    monkeypatch.setattr(settings, "user_endpoints_enabled", True)
    monkeypatch.setattr(settings, "user_endpoints_require_approval", True)
    monkeypatch.setattr(settings, "user_endpoints_allow_share_all", True)
    custom_endpoint.forget()
    yield
    custom_endpoint.forget()


@pytest.fixture
def people(fresh_db, on):
    alice, bob = quick_user("alice@core.test"), quick_user("bob@core.test")
    admin = quick_user("admin@core.test", admin=True)
    return {"id": alice, "email": "alice@core.test"}, {"id": bob, "email": "bob@core.test"}, admin


def _settings(url="https://gpu.example.com/v1", name="Alice GPU", headers=None):
    return endpoints.parse({"name": name, "kind": "llama_cpp", "url": url, "headers": headers or []})


def _create(owner, **kw):
    s, secrets = _settings(**kw)
    return endpoints.create(owner, s, secrets, OK)


@pytest.mark.parametrize("url", [
    "http://gpu.example.com/v1", "https://user:pw@gpu.example.com/v1", "https://gpu.example.com/v1?x=1",
    "https://10.0.0.206:11435/v1", "https://127.1/v1", "https://[::1]/v1", "https://box.local/v1",
    "https://metadata.google.internal/", "https://169.254.169.254/", "https://gpu.example.com:22/v1",
    "https://gpu.example.com/v1/../%2e", "",
])
def test_an_address_must_be_public_https_on_an_allowed_port(fresh_db, url):
    with pytest.raises(EndpointError):
        clean_url(url)


def test_an_address_is_stored_in_one_form_and_never_as_this_server(fresh_db, monkeypatch):
    assert clean_url(" https://GPU.example.com:8443//v1/ ") == "https://gpu.example.com:8443/v1"
    assert clean_url("https://gpu.example.com:443/v1") == "https://gpu.example.com/v1"
    monkeypatch.setattr(settings, "public_base_url", "https://fuse.example.com")
    with pytest.raises(EndpointError):
        clean_url("https://fuse.example.com/v1")


@pytest.mark.parametrize("name,value", [
    ("Host", "x"), ("Content-Length", "1"), ("Transfer-Encoding", "chunked"), ("Proxy-Authorization", "x"),
    ("X-Forwarded-For", "1.2.3.4"), ("Sec-Fetch-Site", "x"), ("Bad Name", "x"), ("X-Key", "a\r\nHost: evil"),
    ("X-Key", "caf\u00e9"),
])
def test_headers_fuse_sets_or_that_break_framing_are_refused(name, value):
    with pytest.raises(EndpointError):
        clean_headers([{"name": name, "value": value}])


def test_custom_headers_keep_their_case_and_whether_they_are_secret():
    out = clean_headers([{"name": "Authorization", "value": "Bearer k", "secret": True},
                         {"name": "User-Agent", "value": "my-box"}, {"name": "", "value": ""}])
    assert out == [{"name": "Authorization", "value": "Bearer k", "secret": True},
                   {"name": "User-Agent", "value": "my-box", "secret": False}]
    with pytest.raises(EndpointError):
        clean_headers([{"name": f"X-H{i}", "value": "v"} for i in range(endpoint_net.MAX_HEADERS + 1)])


def test_the_connection_goes_to_the_address_just_checked(monkeypatch):
    sent = []

    class Inner(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            sent.append(request)
            return httpx.Response(200, json={})

    transport = endpoint_net._PinnedTransport()
    monkeypatch.setattr(transport, "_pool", lambda host: Inner())
    answers = iter([["93.184.216.34"], []])
    monkeypatch.setattr(ssrf, "public_ips", lambda host, port: next(answers))

    async def go():
        async with httpx.AsyncClient(transport=transport) as client:
            await client.get("https://gpu.example.com:8443/v1/models")
            # The same name now resolving to a private address is refused at connect time.
            with pytest.raises(httpx.ConnectError):
                await client.get("https://gpu.example.com:8443/v1/models")

    asyncio.run(go())
    assert len(sent) == 1
    assert str(sent[0].url) == "https://93.184.216.34:8443/v1/models"
    assert sent[0].headers["host"] == "gpu.example.com:8443"
    assert sent[0].extensions["sni_hostname"] == "gpu.example.com"


def test_only_the_owner_uses_an_endpoint_until_an_admin_approves_it(people):
    alice, bob, admin = people
    sid = _create(alice)
    endpoints.set_share(alice, sid, "everyone")
    assert sid in endpoints.visible_ids(alice["id"]) and sid not in endpoints.visible_ids(bob["id"])
    with pytest.raises(LookupError):
        endpoints.set_use(bob, sid, True, ack=True)

    endpoints.approve(admin, sid, "normal")
    # Approved and shared, it still stays out of Bob's lists until he turns it on.
    assert sid not in endpoints.visible_ids(bob["id"])
    with pytest.raises(EndpointError):
        endpoints.set_use(bob, sid, True)  # the warning was not acknowledged
    endpoints.set_use(bob, sid, True, ack=True)
    assert sid in endpoints.visible_ids(bob["id"])
    endpoints.set_hidden(bob, sid, True)
    assert sid not in endpoints.visible_ids(bob["id"])
    endpoints.set_use(bob, sid, True, ack=True)
    endpoints.set_share(alice, sid, "private")  # no approval needed to stop sharing
    assert sid not in endpoints.visible_ids(bob["id"])


def test_approval_tracks_the_reviewed_endpoint_settings(people):
    alice, _, admin = people
    sid = _create(alice)
    initial = endpoints.admin_page()["rows"][0]["review_version"]
    saved, secrets = _settings(name="Renamed GPU")
    endpoints.update(alice, sid, saved, secrets, OK)
    review = endpoints.admin_page()["rows"][0]
    assert review["review_version"] != initial
    with pytest.raises(endpoints.StaleReview):
        endpoints.approve(admin, sid, "normal", initial)
    endpoints.approve(admin, sid, "normal", review["review_version"])
    assert endpoints.admin_page()["rows"][0]["approved"]["name"] == "Renamed GPU"


def test_picked_sharing_reaches_only_invited_people(people):
    alice, bob, admin = people
    carol = {"id": quick_user("carol@core.test"), "email": "carol@core.test"}
    sid = _create(alice)
    endpoints.approve(admin, sid, "normal")
    endpoints.set_share(alice, sid, "picked")
    endpoints.invite(alice, sid, "BOB@core.test")
    endpoints.invite(alice, sid, "nobody@core.test")  # says nothing, adds nothing
    endpoints.set_use(bob, sid, True, ack=True)
    with pytest.raises(LookupError):
        endpoints.set_use(carol, sid, True, ack=True)
    assert sid in endpoints.visible_ids(bob["id"])
    endpoints.uninvite(alice, sid, bob["id"])
    assert sid not in endpoints.visible_ids(bob["id"])


def test_a_change_waits_for_approval_while_others_keep_the_approved_server(people):
    alice, bob, admin = people
    sid = _create(alice, headers=[{"name": "Authorization", "value": "Bearer old", "secret": True}])
    endpoints.approve(admin, sid, "normal")
    endpoints.set_share(alice, sid, "everyone")
    endpoints.set_use(bob, sid, True, ack=True)

    # A new secret value under the same header goes live for everyone at once.
    s, secrets = endpoints.parse({"name": "Alice GPU", "kind": "llama_cpp", "url": "https://gpu.example.com/v1",
                                  "headers": [{"name": "Authorization", "value": "Bearer new", "secret": True}]})
    assert endpoints.update(alice, sid, s, secrets, OK) == "live"
    src = sources.get(sid)
    assert src.headers("approved")["Authorization"] == src.headers("latest")["Authorization"] == "Bearer new"

    # A new address waits; Alice gets it now, Bob keeps the approved one.
    s, secrets = endpoints.parse({"name": "Alice GPU", "kind": "llama_cpp", "url": "https://other.example.com/v1",
                                  "headers": [{"name": "Authorization", "value": "", "secret": True}]},
                                 endpoints.own_secrets(alice, sid))
    assert endpoints.update(alice, sid, s, secrets, OK) == "review"
    src = sources.get(sid)
    assert src.base(src.version(alice["id"])) == "https://other.example.com/v1"
    assert src.base(src.version(bob["id"])) == "https://gpu.example.com/v1"
    assert src.headers("latest")["Authorization"] == "Bearer new"  # left blank: kept

    # Approving a new host turns it off for Bob: he sees the warning again.
    endpoints.approve(admin, sid, "normal")
    assert sid not in endpoints.visible_ids(bob["id"])


def test_the_instance_switch_stops_every_endpoint(people, monkeypatch):
    alice, _bob, admin = people
    sid = _create(alice)
    endpoints.approve(admin, sid, "normal")
    monkeypatch.setattr(settings, "user_endpoints_enabled", False)
    assert endpoints.visible_ids(alice["id"]) == frozenset()
    slug = sources.get(sid).slug
    assert asyncio.run(sources.pick(f"ep/{slug}/qwen3", user_id=alice["id"])) is None


def test_each_user_has_a_limit(people, monkeypatch):
    alice, _bob, _admin = people
    monkeypatch.setattr(settings, "user_endpoints_max_per_user", 1)
    _create(alice)
    with pytest.raises(EndpointError):
        _create(alice, name="Second")


def test_routing_and_listing_follow_who_may_use_it(people, upstream):
    alice, bob, admin = people
    sid = _create(alice)
    slug = sources.get(sid).slug
    upstream.on("GET", "gpu.example.com/v1/models", MODELS)
    model = f"ep/{slug}/qwen3"
    assert model in asyncio.run(sources.models_union(user_id=alice["id"]))
    assert model not in asyncio.run(sources.models_union(user_id=bob["id"]))
    assert asyncio.run(sources.pick(model, user_id=bob["id"])) is None
    assert sources.pool_denial(model, bob["id"], None).startswith("Endpoint: not available.")

    endpoints.approve(admin, sid, "normal")
    endpoints.set_share(alice, sid, "everyone")
    endpoints.set_use(bob, sid, True, ack=True)
    src, picked = asyncio.run(sources.pick(model, user_id=bob["id"]))
    assert src.source_id == sid and picked == model
    groups = asyncio.run(sources.models_by_source(user_id=bob["id"]))
    group = next(g for g in groups if g["type"] == "endpoint")
    assert group["shared_by"] == "alice@core.test" and "shared by alice@core.test" in group["title"]
    assert next(g for g in asyncio.run(sources.models_by_source(user_id=alice["id"])) if g["type"] == "endpoint")["shared_by"] == ""


def test_a_borrowed_request_carries_nothing_that_names_its_sender(people, upstream):
    alice, bob, admin = people
    sid = _create(alice)
    endpoints.approve(admin, sid, "normal")
    slug = sources.get(sid).slug
    upstream.on("GET", "gpu.example.com/v1/models", MODELS)
    upstream.on("POST", "gpu.example.com/v1/chat/completions", httpx.Response(200, json=completion()))
    tool = {"type": "function", "function": {"name": "run", "parameters": {"type": "object"}}}
    body = {"model": f"ep/{slug}/qwen3", "user": "bob@core.test", "prompt_cache_key": "t1", "n": 4, "tools": [tool],
            "messages": [{"role": "system", "content": "Bob's profile"}, {"role": "user", "content": "hi", "fuse_id": 3}]}

    src = sources.get(sid)
    assert asyncio.run(src.chat(body, user_id=bob["id"])).status == 200
    sent = upstream.sent("chat/completions")[-1]
    assert sent["model"] == "qwen3" and sent["tools"] == [tool]
    assert not {"user", "prompt_cache_key", "n"} & set(sent) and "fuse_id" not in sent["messages"][1]

    # Chat-only approval: no tools and none of Bob's system prompt.
    endpoints.approve(admin, sid, "chat_only")
    asyncio.run(sources.get(sid).chat(body, user_id=bob["id"]))
    sent = upstream.sent("chat/completions")[-1]
    assert "tools" not in sent and sent["messages"][0] == {"role": "system", "content": custom_endpoint.CHAT_ONLY_PROMPT}
    # The owner's own requests are never cut down.
    asyncio.run(sources.get(sid).chat(body, user_id=alice["id"]))
    assert upstream.sent("chat/completions")[-1]["n"] == 4


def test_the_owners_terms_bound_what_borrowers_list_and_run(people, upstream):
    from app import db
    from app.sources import pool_policy

    alice, bob, admin = people
    sid = _create(alice)
    endpoints.approve(admin, sid, "normal")
    slug = sources.get(sid).slug
    two = httpx.Response(200, json={"data": [{"id": "qwen3"}, {"id": "llama4"}]})
    upstream.on("GET", "gpu.example.com/v1/models", two)
    upstream.on("POST", "gpu.example.com/v1/chat/completions", httpx.Response(200, json=completion()))
    body = {"model": f"ep/{slug}/llama4", "messages": [{"role": "user", "content": "hi"}]}

    endpoints.set_terms(alice, sid, "1k", "", [f"ep/{slug}/qwen3"])
    with pytest.raises(EndpointError):
        endpoints.set_terms(alice, sid, "lots", "", None)

    src = sources.get(sid)
    for _ in range(2):
        assert asyncio.run(src.models(user_id=bob["id"])) == [f"ep/{slug}/qwen3"]
    assert asyncio.run(src.models(user_id=alice["id"])) == [f"ep/{slug}/qwen3", f"ep/{slug}/llama4"]
    assert asyncio.run(src.chat(body, user_id=bob["id"])).status == 403
    assert asyncio.run(src.chat(body, user_id=alice["id"])).status == 200

    db.execute("INSERT INTO usage_events (user_id, source_id, model, total_tokens, created_at) VALUES (?,?,?,?,?)",
               (bob["id"], sid, f"ep/{slug}/qwen3", 1000, db.now()))
    pool_policy._use_cache.clear()
    body["model"] = f"ep/{slug}/qwen3"
    assert asyncio.run(src.chat(body, user_id=bob["id"])).status == 429
    assert endpoints.page(alice)["own"][0]["terms"] == {"cap_person": "1k", "cap_total": "", "models": [f"ep/{slug}/qwen3"]}


def test_deleting_an_account_removes_its_endpoints(people):
    from app import accounts, db

    alice, _bob, admin = people
    sid = _create(alice)
    accounts.delete_user(alice["id"], actor_id=admin)
    assert db.fetchone("SELECT id FROM sources WHERE id=?", (sid,)) is None


def _checks(upstream, monkeypatch, models, reply):
    async def public(url):
        return ["93.184.216.34"]

    monkeypatch.setattr(endpoints, "public_addresses", public)
    upstream.on("GET", "gpu.example.com/v1/models", httpx.Response(200, json={"data": models}))
    upstream.on("POST", "gpu.example.com/v1/chat/completions", reply)
    s, secrets = _settings()
    return asyncio.run(endpoints.run_checks(s, secrets))


MIXED = [{"id": "cold", "status": {"value": "unloaded"}}, {"id": "warm", "status": {"value": "loaded"}}]


def test_the_test_chat_prefers_a_model_already_loaded(fresh_db, on, upstream, monkeypatch):
    checks = _checks(upstream, monkeypatch, MIXED, httpx.Response(200, json=completion("OK")))
    assert upstream.sent("chat/completions")[0]["model"] == "warm" and endpoints.checks_pass(checks)


def test_the_test_chat_must_generate_tokens(fresh_db, on, upstream, monkeypatch):
    empty = completion("", usage={"prompt_tokens": 5, "completion_tokens": 0, "total_tokens": 5})
    checks = _checks(upstream, monkeypatch, MIXED, httpx.Response(200, json=empty))
    assert not endpoints.checks_pass(checks) and "no text" in checks[2]["detail"]


def test_a_model_still_loading_says_to_test_again(fresh_db, on, upstream, monkeypatch):
    checks = _checks(upstream, monkeypatch, [{"id": "cold", "status": {"value": "unloaded"}}], httpx.ReadTimeout("slow"))
    assert not endpoints.checks_pass(checks)
    assert "loads a model on first use" in checks[2]["detail"]


def test_an_endpoint_whose_test_chat_fails_is_not_saved(people, monkeypatch):
    from app import db
    from tests.core.auth._support import sign_in, web_client

    alice, _bob, _admin = people
    failed = OK + [{"name": "Models", "ok": True, "detail": "1 model"}, {"name": "Chat", "ok": False, "detail": "Failed"}]

    async def run_checks(settings_, secrets):
        return failed

    monkeypatch.setattr(endpoints, "run_checks", run_checks)
    with web_client() as web:
        sign_in(web, alice["id"])
        res = web.post("/sources/endpoints", json={"name": "Alice GPU", "kind": "llama_cpp", "url": "https://gpu.example.com/v1"})
    assert res.status_code == 400 and res.json()["checks"] == failed
    assert db.fetchone("SELECT id FROM sources WHERE type='endpoint'") is None


def test_closing_an_unread_stream_frees_its_slot(people, upstream, monkeypatch):
    from ._support import sse_response

    alice, _, _ = people
    src = sources.get(_create(alice))
    monkeypatch.setattr(custom_endpoint, "CONCURRENCY", 1)
    monkeypatch.setattr(custom_endpoint, "QUEUE_WAIT_S", 0.1)
    upstream.on("GET", "/models", MODELS)
    upstream.on("POST", "/chat/completions", lambda _: sse_response())

    async def go():
        for _ in range(2):
            result = await src.chat({"model": "qwen3", "stream": True}, user_id=alice["id"])
            assert result.status == 200
            await result.stream.aclose()

    asyncio.run(go())


def test_catalog_refresh_is_shared_and_timeout_keeps_cached_models(monkeypatch):
    src = custom_endpoint.EndpointSource({"id": -1, "name": "test"}, {"owner": 1}, [])
    key = (-1, "latest")
    model = "ep/test/model"
    monkeypatch.setitem(custom_endpoint._catalogs, key, (0, [model], {}))
    calls = []

    async def timeout(coro, seconds):
        coro.close()
        calls.append(seconds)
        raise asyncio.TimeoutError

    async def go():
        monkeypatch.setattr(custom_endpoint.asyncio, "wait_for", timeout)
        assert await asyncio.gather(src.models(user_id=1), src.models(user_id=1)) == [[model], [model]]
        assert await src.models(user_id=1) == [model]

    asyncio.run(go())
    assert calls == [20]
