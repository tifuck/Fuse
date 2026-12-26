"""Web egress: which exit a user's requests take, and the connector transport.

No connector is real: agent_hub.call is a fake that plays a raw HTTP reply back
as the http op's chunk frames, the way a connector relays what a site sent.
"""
import asyncio
import base64
import gzip
import threading
import zlib
from contextlib import nullcontext
from types import SimpleNamespace

import httpx
import pytest

from app import agent_hub, db, skill_install
from app.agent_hub import AgentError
from app.config import settings
from app.search import client, egress, engine, health, policy, ssrf
from app.search.providers import mojeek
from app.search.engine import fetch_url, search_bulk
from app.search.providers.base import ProviderResponse

from ..helpers import quick_user, wait_until_async
from ._support import Engines, Hang, hit, run

REAL_SELECTED = egress._selected
REAL_READY = egress._ready
PAGE = (
    "<html><head><title>Doc</title></head><body><article><h1>Doc</h1>"
    "<p>{} has enough useful words to be read and extracted safely by the page reader.</p></article></body></html>"
)


def reply(body, status=b"200 OK", headers=b"Content-Type: text/html; charset=utf-8\r\n"):
    return b"HTTP/1.1 " + status + b"\r\n" + headers + b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body


class Connector:
    """agent_hub.call for the http op: relays ``reply`` in small chunks, then
    answers ``result`` (None: never, a site that keeps the connection open)."""

    def __init__(self, reply=b"", result={"ok": True, "out": "eof"}):
        self.reply = reply
        self.result = result
        self.jobs = []
        self.cancelled = 0

    async def __call__(self, user_id, host_id, op, args=None, timeout=30.0, on_chunk=None):
        self.jobs.append((user_id, host_id, op, dict(args)))
        for at in range(0, len(self.reply), 7):
            on_chunk("b64", base64.b64encode(self.reply[at:at + 7]).decode())
            await asyncio.sleep(0)
        if self.result is None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
        if isinstance(self.result, BaseException):
            raise self.result
        return dict(self.result)

    def request(self, n=-1):
        return base64.b64decode(self.jobs[n][3]["req"])


def pick(monkeypatch, picked, online=None, version="1.11.0", only_user=None):
    """picked: [(host id, public ip)] for every user, or for only_user."""
    up = {host for host, _ in picked} if online is None else set(online)
    monkeypatch.setattr(egress, "_ready", REAL_READY)
    monkeypatch.setattr(egress, "_selected", lambda uid: list(picked) if only_user in (None, uid) else [])
    monkeypatch.setattr(agent_hub, "is_online", lambda uid, host: host in up)
    monkeypatch.setattr(agent_hub, "connector_version", lambda uid, host: version)


def connector(monkeypatch, *args, **kw):
    fake = Connector(*args, **kw)
    monkeypatch.setattr(agent_hub, "call", fake)
    return fake


# -- which exit ---------------------------------------------------------------

def test_no_machine_refuses_without_a_request(monkeypatch, web, dns):
    pick(monkeypatch, [])
    dns.add("example.com", "93.184.216.10")
    web.page("https://example.com/doc", PAGE.format("The server"))

    assert not egress.available(1)
    [result] = run(search_bulk(["python asyncio"], user_id=1))
    extract, _, error = run(fetch_url("https://example.com/doc", user_id=1, allowed=set()))

    assert result.error == egress.NOT_SET_UP and not result.hits
    assert extract is None and error == egress.NOT_SET_UP
    assert web.requests == []


def test_requests_rotate_over_networks_not_machines(monkeypatch):
    picked = [(1, "203.0.113.5"), (2, "203.0.113.5"), (3, "198.51.100.7"), (4, "")]
    pick(monkeypatch, picked)
    assert [egress.pick(9) for _ in range(4)] == [1, 3, 4, 1]

    # The second machine behind 203.0.113.5 only stands in for the first.
    pick(monkeypatch, picked, online={2, 3})
    assert {egress.pick(9) for _ in range(4)} == {2, 3}


def test_offline_or_old_connectors_never_fall_back_to_the_server(monkeypatch, web, dns):
    dns.add("example.com", "93.184.216.10")
    web.page("https://example.com/doc", PAGE.format("The server"))
    for kw in ({"online": set()}, {"version": "1.10.0"}):
        pick(monkeypatch, [(5, "203.0.113.5")], **kw)
        extract, _, error = run(fetch_url("https://example.com/doc", user_id=1, allowed=set()))
        assert extract is None and error == egress.OFFLINE
    assert web.requests == []


@pytest.mark.usefixtures("fresh_db")
def test_a_user_picks_only_their_own_connectors(monkeypatch):
    monkeypatch.setattr(egress, "_selected", REAL_SELECTED)
    mine, other = quick_user("a@core.test"), quick_user("b@core.test")
    ids = {}
    for uid, alias, auth in ((mine, "pc", "agent"), (mine, "ssh", "password"), (other, "theirs", "agent")):
        with db.tx() as conn:
            conn.execute(
                "INSERT INTO user_hosts (user_id, alias, hostname, username, auth_type, secret, created_at, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?)", (uid, alias, "host.invalid", "dev", auth, "", db.now(), db.now()))
            ids[alias] = int(db.last_id(conn))

    egress.save(mine, list(ids.values()))

    assert REAL_SELECTED(mine) == [(ids["pc"], "")]  # not the SSH host, not someone else's
    assert REAL_SELECTED(other) == []
    assert [m["alias"] for m in egress.machines(mine)] == ["pc"]
    egress.save(mine, [])
    assert REAL_SELECTED(mine) == []


# -- through the connector ----------------------------------------------------

def test_a_page_read_leaves_through_the_connector_pinned_to_a_vetted_ip(monkeypatch, web, dns):
    dns.add("example.com", "93.184.216.10")
    pick(monkeypatch, [(5, "203.0.113.5")])
    body = gzip.compress(PAGE.format("The connector").encode())
    fake = connector(monkeypatch, reply(body, headers=b"Content-Type: text/html\r\nContent-Encoding: gzip\r\n"), result=None)

    extract, _, error = run(fetch_url("https://example.com/doc?x=1", user_id=1, allowed=set()))

    assert not error and "The connector" in extract.text
    [(user_id, host_id, op, args)] = fake.jobs
    assert (user_id, host_id, op) == (1, 5, "http")
    assert (args["host"], args["ip"], args["port"]) == ("example.com", "93.184.216.10", 443)
    sent = fake.request().lower()
    assert sent.startswith(b"get /doc?x=1 http/1.1\r\n") and b"\r\nhost: example.com\r\n" in sent
    assert b"\r\nconnection: close\r\n" in sent
    assert fake.cancelled == 1, "the reply was complete: the connector must not wait for the site to close"
    assert web.requests == [], "nothing may leave from the server"


def test_what_a_connector_answered_is_cached_for_its_user_only(monkeypatch, web, dns):
    dns.add("example.com", "93.184.216.10")
    web.page("https://example.com/doc", PAGE.format("The other machine"))
    pick(monkeypatch, [(5, "203.0.113.5"), (7, "203.0.113.7")])
    monkeypatch.setattr(egress, "_selected", lambda uid: [(5, "203.0.113.5")] if uid == 1 else [(7, "203.0.113.7")])
    fake = connector(monkeypatch, reply(PAGE.format("The connector").encode()))

    def read(user_id):
        return run(fetch_url("https://example.com/doc", user_id=user_id, allowed=set()))[0].text

    assert "The connector" in read(1)
    assert "The other machine" in read(2)
    assert "The connector" in read(1) and "The other machine" in read(2)
    assert len(fake.jobs) == 1 and len(web.requests) == 1


def test_the_transport_refuses_private_addresses_and_plain_http(monkeypatch, dns):
    dns.add("intranet.example", "10.0.0.8")
    fake = connector(monkeypatch, reply(b"ok"))

    async def get(url):
        async with httpx.AsyncClient(transport=egress.ConnectorTransport(1, 5, 1000)) as http:
            return await http.get(url)

    for url in ("https://10.0.0.5/", "https://127.0.0.1/", "https://intranet.example/", "https://[::1]/"):
        with pytest.raises(httpx.ConnectError):
            run(get(url))
    with pytest.raises(httpx.UnsupportedProtocol):
        run(get("http://example.com/"))
    assert fake.jobs == []


@pytest.mark.parametrize("result, raw, error", [
    ({"ok": False, "error": "timed out"}, b"", httpx.ReadTimeout),
    ({"ok": False, "error": "tls failed"}, b"", httpx.ConnectError),
    (AgentError("agent is offline"), b"", httpx.ConnectError),
    ({"ok": True, "out": "eof"}, b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nshort", httpx.RemoteProtocolError),
    ({"ok": True, "out": "eof"}, b"not http at all\r\n\r\n", httpx.RemoteProtocolError),
])
def test_connector_failures_surface_as_the_matching_http_error(monkeypatch, dns, result, raw, error):
    dns.add("example.com", "93.184.216.10")
    connector(monkeypatch, raw, result=result)

    async def get():
        async with httpx.AsyncClient(transport=egress.ConnectorTransport(1, 5, 1000)) as http:
            return await http.get("https://example.com/")

    with pytest.raises(error):
        run(get())


def test_headers_then_bounded_body_before_eof_and_early_close_cancels(monkeypatch):
    release = asyncio.Event()
    cancelled = asyncio.Event()

    async def send(*args, on_chunk, **kwargs):
        try:
            on_chunk("b64", base64.b64encode(b"HTTP/1.1 200 OK\r\nContent-Length: 90000\r\n\r\n").decode())
            await release.wait()
            on_chunk("b64", base64.b64encode(b"x" * 70000).decode())
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def read():
        transport = egress.ConnectorTransport(1, 5, 100_000)
        async with httpx.AsyncClient(transport=transport) as http:
            async with http.stream("GET", "https://93.184.216.10/") as response:
                assert response.status_code == 200 and not cancelled.is_set()
                release.set()
                chunk = await anext(response.aiter_bytes())
                assert chunk == b"x" * egress.READ_CHUNK and not cancelled.is_set()
            assert cancelled.is_set()
            assert transport._slots._value == egress.MACHINE_CONCURRENCY

    monkeypatch.setattr(agent_hub, "call", send)
    run(asyncio.wait_for(read(), 5))


def test_streamed_raw_deflate_split_after_one_byte_is_capped(monkeypatch):
    raw = zlib.compress(b"a" * 10_000, wbits=-zlib.MAX_WBITS)

    async def send(*args, on_chunk, **kwargs):
        for packet in (b"HTTP/1.1 200 OK\r\nContent-Encoding: deflate\r\nTransfer-Encoding: chunked\r\n\r\n",
                       b"1\r\n" + raw[:1] + b"\r\n", b"%x\r\n" % (len(raw) - 1) + raw[1:] + b"\r\n0\r\n\r\n"):
            on_chunk("b64", base64.b64encode(packet).decode())
        return {"ok": True, "out": "eof"}

    async def get():
        transport = client.CappedTransport(100, inner=egress.ConnectorTransport(1, 5, 100))
        async with httpx.AsyncClient(transport=transport) as http:
            return (await http.get("https://93.184.216.10/")).content

    monkeypatch.setattr(agent_hub, "call", send)
    assert run(get()) == b"a" * 100


@pytest.mark.parametrize("version, method, headers, content, keep", [
    ("1.19.0", "GET", {}, b"", True),
    ("1.18.9", "GET", {}, b"", False),
    ("", "GET", {}, b"", False),
    ("1.19.1", "POST", {}, b"", False),
    ("1.19.1", "GET", {}, b"body", False),
    ("1.19.1", "GET", {"Authorization": "example"}, b"", False),
    ("1.19.1", "GET", {"Upgrade": "websocket"}, b"", False),
    ("1.19.1", "GET", {"Connection": "Upgrade"}, b"", False),
])
def test_only_new_connectors_get_keep_for_safe_gets(monkeypatch, version, method, headers, content, keep):
    pick(monkeypatch, [(5, "")], version=version)
    fake = connector(monkeypatch, reply(b"ok"))

    async def get():
        async with httpx.AsyncClient(transport=egress.ConnectorTransport(1, 5, 100)) as http:
            return await http.request(method, "https://93.184.216.10/", headers=headers, content=content)

    assert run(get()).content == b"ok"
    assert fake.jobs[0][3].get("keep", False) is keep
    assert (b"connection: keep-alive\r\n" if keep else b"connection: close\r\n") in fake.request().lower()


def test_dns_fanout_shares_only_a_pending_lookup_even_if_one_reader_cancels(dns):
    dns.add("docs.example", "93.184.216.10")

    async def read():
        first, second = [asyncio.create_task(ssrf.resolve_public("docs.example", 443)) for _ in range(2)]
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert await second == ["93.184.216.10"]
        dns.add("docs.example", "10.0.0.1")
        assert await ssrf.resolve_public("docs.example", 443) == []

    run(read())
    assert dns.lookups == ["docs.example", "docs.example"]


# -- a proxy on the connector ----------------------------------------------------

@pytest.mark.parametrize("url, want", [
    ("socks5://u%40x:p%3Ass@gw.example.com:824", {"host": "gw.example.com", "port": 824, "user": "u@x", "pass": "p:ss"}),
    ("SOCKS5H://10.0.0.2:1080/", {"host": "10.0.0.2", "port": 1080, "user": "", "pass": ""}),
])
def test_a_socks5_url_is_read_whole(url, want):
    assert egress.parse_proxy(url) == want


@pytest.mark.parametrize("url", [
    "http://gw.example.com:8080", "socks4://gw.example.com:1080", "socks5://gw.example.com",
    "socks5://gw.example.com:99999", "socks5://:p@gw.example.com:1080", "socks5://gw.example.com:1080/path",
    "socks5://" + "u" * 256 + ":p@gw.example.com:1080", "gw.example.com:1080",
])
def test_anything_else_is_not_a_proxy(url):
    with pytest.raises(ValueError):
        egress.parse_proxy(url)


def test_a_proxy_goes_to_the_connector_as_an_address_with_its_login(monkeypatch, dns):
    dns.add("example.com", "93.184.216.10")
    dns.add("gw.example.com", "93.184.216.20")
    pick(monkeypatch, [(5, "203.0.113.5")], version="1.17.0")
    monkeypatch.setattr(egress, "proxy", lambda uid, host: "socks5://u:p@gw.example.com:824")
    fake = connector(monkeypatch, reply(b"ok"))

    async def get():
        async with httpx.AsyncClient(transport=egress.ConnectorTransport(1, 5, 1000)) as http:
            return await http.get("https://example.com/")

    assert run(get()).text == "ok"
    args = fake.jobs[0][3]
    assert args["ip"] == "93.184.216.10", "the site stays pinned by the server"
    assert args["proxy"] == {"ip": "93.184.216.20", "port": 824, "user": "u", "pass": "p"}

    # A proxy name must be public, like a site's; an address may be the machine's own network.
    dns.add("gw.example.com", "10.0.0.2")
    with pytest.raises(httpx.ConnectError):
        run(get())
    monkeypatch.setattr(egress, "proxy", lambda uid, host: "socks5://127.0.0.1:1080")
    run(get())
    assert fake.jobs[-1][3]["proxy"] == {"ip": "127.0.0.1", "port": 1080, "user": "", "pass": ""}


def test_a_connector_too_old_for_its_proxy_is_never_used_without_it(monkeypatch, dns):
    dns.add("example.com", "93.184.216.10")
    pick(monkeypatch, [(5, "203.0.113.5")], version="1.16.1")
    monkeypatch.setattr(egress, "proxy", lambda uid, host: "socks5://198.51.100.20:1080")
    fake = connector(monkeypatch, reply(b"ok"))

    with pytest.raises(egress.NoEgress):
        egress.pick(1)

    async def get():
        async with httpx.AsyncClient(transport=egress.ConnectorTransport(1, 5, 1000)) as http:
            return await http.get("https://example.com/")

    with pytest.raises(httpx.ConnectError):
        run(get())
    assert fake.jobs == []


@pytest.mark.usefixtures("fresh_db")
def test_a_proxy_is_saved_encrypted_and_only_for_a_picked_machine(monkeypatch):
    monkeypatch.setattr(egress, "_selected", REAL_SELECTED)
    uid = quick_user("proxy@core.test")
    with db.tx() as conn:
        conn.execute(
            "INSERT INTO user_hosts (user_id, alias, hostname, username, auth_type, secret, created_at, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?)", (uid, "pc", "host.invalid", "dev", "agent", "", db.now(), db.now()))
        host = int(db.last_id(conn))
    url = "socks5://u:secret@gw.example.com:824"

    with pytest.raises(ValueError):
        egress.save(uid, [], {host: url})
    with pytest.raises(ValueError):
        egress.save(uid, [host], {host: "http://gw.example.com:824"})
    egress.save(uid, [host], {host: url})

    stored = db.fetchone("SELECT web_proxy FROM user_hosts WHERE id=?", (host,))["web_proxy"]
    assert "secret" not in stored
    assert egress.proxy(uid, host) == url
    [machine] = egress.machines(uid)
    assert machine["proxy"] == "socks5://u:•••@gw.example.com:824"
    egress.save(uid, [host])
    assert egress.proxy(uid, host) == url, "saving the picks alone keeps the proxy"
    egress.save(uid, [host], {host: ""})
    assert egress.proxy(uid, host) == ""


def test_a_page_fetched_before_a_proxy_is_set_is_not_served_after(monkeypatch, dns):
    dns.add("example.com", "93.184.216.10")
    pick(monkeypatch, [(5, "203.0.113.5")], version="1.17.0")
    proxies = {}
    monkeypatch.setattr(egress, "proxy", lambda uid, host: proxies.get(host, ""))
    fake = connector(monkeypatch, reply(PAGE.format("The connector").encode()))

    def read():
        return run(fetch_url("https://example.com/doc", user_id=1, allowed=set()))[0].text

    read()
    read()
    assert len(fake.jobs) == 1, "the same way out reads from the cache"
    proxies[5] = "socks5://93.184.216.20:1080"
    read()
    assert len(fake.jobs) == 2 and "proxy" in fake.jobs[-1][3], "a new proxy fetches again, through it"


# -- what stays with the server, what follows the exit ----------------------------

def test_site_keys_never_travel_through_a_users_machine(monkeypatch):
    pick(monkeypatch, [(5, "203.0.113.5")])
    monkeypatch.setattr(settings, "github_token", "site-github-token")
    seen = {}

    def provider(name, hits):
        async def search(http, query, *, recency_days, timeout):
            seen[name] = http
            return ProviderResponse(hits=hits, status=200, error=None if hits else "empty")
        return search

    for attr in ("_ddg", "_bing", "_yahoo", "_google", "_mojeek", "_hn", "_wiki", "_quotes"):
        monkeypatch.setattr(getattr(engine, attr), "search", provider(attr, [hit("https://example.com/a")]))

    run(search_bulk(["python asyncio guide"], user_id=1))

    assert seen["_ddg"] is client._connector_clients[(1, 5)][0]
    assert skill_install._site_token(settings.github_token) == "site-github-token"
    with egress.through(1):
        assert skill_install._site_token(settings.github_token) == ""


def test_one_flagged_exit_rests_an_engine_for_that_exit_only(monkeypatch):
    pick(monkeypatch, [(5, "203.0.113.5"), (6, "198.51.100.7")])
    with egress.through(1):
        assert egress.current() == (1, 5)
        health.record("ddg", "blocked", 120)
        assert health.resting("ddg")
    with egress.through(1):
        assert egress.current() == (1, 6)
        assert not health.resting("ddg")


def test_exit_state_follows_ip_and_proxy_credentials_but_counts_stay_with_the_machine(monkeypatch):
    picked = [(5, "93.184.216.10")]
    pick(monkeypatch, picked, version="1.19.0")
    url = "socks5://login:made-up@127.0.0.1:1234"
    monkeypatch.setattr(egress, "proxy", lambda uid, host: url)

    def use_exit():
        with egress.through(1):
            key = egress.key()
            assert "login" not in key and "made-up" not in key
            assert key not in mojeek._tokens and not health.resting("ddg")
            assert not client.get_client().cookies.get("state")
            client.get_client().cookies.set("state", "one")
            mojeek._tokens[key] = ("one", 0)
            health.record("ddg", "blocked", 1)

    use_exit()
    url = url.replace("made-up", "different")
    use_exit()
    picked[0] = (5, "93.184.216.11")
    use_exit()
    [counts] = health._pending.values()
    assert counts[health.OUTCOMES.index("blocked")] == 3


def test_cold_search_fetch_and_cache_checks_do_not_run_sql_on_the_loop(monkeypatch, dns, web):
    main = threading.get_ident()
    reads = []

    def rows(sql, args):
        assert threading.get_ident() != main
        reads.append(sql)
        return [{"id": 7, "web_ip": "", "web_proxy": ""}] if "user_hosts" in sql else []

    monkeypatch.setattr(egress, "_selected", REAL_SELECTED)
    monkeypatch.setattr(policy, "_cached", None)
    monkeypatch.setattr(db, "fetchall", rows)
    Engines(monkeypatch, ddg=[hit("https://example.com/")])
    dns.add("example.com", "93.184.216.10")
    web.page("https://example.com/", PAGE.format("Public"))

    async def read():
        assert not engine.is_fetch_cached("https://example.com/", user_id=1)
        assert not engine.is_host_blocked("https://example.com/", user_id=1)
        await search_bulk(["useful search"], user_id=1)
        egress._selected_cache.clear()
        assert (await fetch_url("https://example.com/", user_id=1, allowed=set()))[0] is not None

    run(read())
    assert sum("user_hosts" in sql for sql in reads) == 2


def test_detect_reads_and_writes_off_loop_in_one_batch(monkeypatch):
    main = threading.get_ident()
    batches = []

    def machines(uid):
        assert threading.get_ident() != main
        return [{"id": host} for host in (5, 6, 7)]

    async def detect(uid, host):
        return f"93.184.216.{host}" if host != 6 else ""

    def store(sql, rows):
        assert threading.get_ident() != main
        batches.append(rows)

    monkeypatch.setattr(egress, "machines", machines)
    monkeypatch.setattr(egress, "detect_ip", detect)
    monkeypatch.setattr(db, "tx", lambda: nullcontext(SimpleNamespace(executemany=store)))
    run(egress.detect(1))
    assert batches == [[("93.184.216.5", 5, 1), ("93.184.216.7", 7, 1)]]


def test_a_stalled_connector_holds_only_a_few_of_the_shared_search_slots(monkeypatch):
    pick(monkeypatch, [(5, "203.0.113.5")], online={5, 7})
    monkeypatch.setattr(egress, "_selected", lambda uid: [(5, "203.0.113.5")] if uid == 1 else [(7, "203.0.113.7")])
    stalled = Hang()

    async def ddg_search(query):
        if egress.current()[1] == 5:
            return await stalled(query)
        return ProviderResponse(hits=[hit("https://example.com/" + query.replace(" ", "-"))], status=200)

    Engines(monkeypatch, ddg=ddg_search)
    monkeypatch.setattr(engine, "QUERY_SOFT_DEADLINE", 0.0)
    monkeypatch.setattr(engine, "QUERY_DEADLINE", 600.0)

    async def body():
        stuck = [asyncio.create_task(search_bulk([f"stuck query {n}"], user_id=1)) for n in range(6)]
        await wait_until_async(lambda: stalled.started >= engine.CONNECTOR_SEARCH_CONCURRENCY)
        for _ in range(50):
            await asyncio.sleep(0)
        assert stalled.started == engine.CONNECTOR_SEARCH_CONCURRENCY, "the rest wait for this user's own slots"
        [other] = await asyncio.wait_for(search_bulk(["another users query"], user_id=2), 10)
        assert other.kind == "ok"
        for task in stuck:
            task.cancel()
        await asyncio.gather(*stuck, return_exceptions=True)
        assert not engine._connector_sems, "an idle user keeps no entry"

    run(body())
