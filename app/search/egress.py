"""Where web requests leave from: one of the user's connectors, or this server.

A user picks connectors under Settings › Web search. Every search, page read
and skill download of theirs then goes out through one of them, in turn over
the distinct public IPs they give. Nothing ever leaves from this server: with
none picked the user has no web access. A picked connector may have a SOCKS5
proxy: the connector, not this server, then reaches the site through it.

The server still resolves every name and hands the connector one vetted public
IP (the connector's `http` op is a pinned TLS pipe that does no DNS), so a
request through a connector can reach the user's own network no more than one
from the server can. What comes back is only as trustworthy as that machine:
results fetched through a connector are cached per user (`scope`).
"""
from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import contextvars
import hashlib
import ipaddress
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

import h11
import httpx

from .. import crypto
from .ssrf import ascii_host, is_blocked_host, resolve_public

MIN_VERSION = (1, 11, 0)  # first connector with the `http` op
PROXY_VERSION = (1, 17, 0)  # first connector whose `http` op takes a `proxy`
KEEP_VERSION = (1, 19, 0)
PROXY_MAX = 1024
PENDING_MAX = 1_048_576  # a slow reader must not block the connector's shared receive loop
READ_CHUNK = 32_768
MACHINE_CONCURRENCY = 8  # of the connector's 128 job slots, shared with coding work
REQUEST_MAX = 65_536  # the connector refuses a larger request
HEAD_ROOM = 65_536  # status line and headers, on top of the body cap
HOP_SLACK = 1.5  # seconds a request may spend getting to the connector and back
NOT_SET_UP = (
    "Web access is not set up: no machine is selected for it (Settings › Web search). "
    "Do not retry; tell the user."
)
OFFLINE = (
    "Web access is unavailable: no machine selected for it is online with connector "
    f"{'.'.join(map(str, MIN_VERSION))} or newer (Settings › Web search). Do not retry; tell the user."
)
USER_HINT = "Web access is not available: pick an online machine under Settings › Web search."
_IP_ECHO = ("https://api.ipify.org/", "https://icanhazip.com/")
_SELECTED_TTL = 10.0


@dataclass(frozen=True)
class _Route:
    via: tuple[int, int]
    key: str
    scope: str
    proxy: str = field(repr=False, compare=False)


_via: contextvars.ContextVar[_Route | None] = contextvars.ContextVar("fuse_web_egress", default=None)
_selected_cache: dict[int, tuple[float, list[tuple[int, str]], dict[int, str]]] = {}
_cache_only = contextvars.ContextVar("web_cache_only", default=False)
_lock = threading.RLock()
_generation = 0
_turn: dict[int, int] = {}


class NoEgress(Exception):
    """The user has no way out to the web right now; str() is for the model."""


def supports(version: str, minimum: tuple[int, int, int] = MIN_VERSION) -> bool:
    try:
        return tuple(int(part) for part in str(version).split(".")[:3]) >= minimum
    except ValueError:
        return False


def parse_proxy(raw: str) -> dict:
    """A SOCKS5 proxy URL as {host, port, user, pass}; ValueError says what is wrong.
    socks5h:// is taken too: the connector always hands the proxy an address."""
    text = str(raw or "").strip()
    try:
        url = urlsplit(text)
        port = url.port
    except ValueError:
        raise ValueError("Not a proxy URL: use socks5://user:pass@host:port") from None
    if len(text) > PROXY_MAX or url.scheme.lower() not in ("socks5", "socks5h"):
        raise ValueError("Only SOCKS5 proxies work: socks5://user:pass@host:port")
    host = ascii_host(url.hostname or "")
    if not host or not port or url.path not in ("", "/") or url.query or url.fragment:
        raise ValueError("A proxy URL needs a host and a port: socks5://user:pass@host:port")
    user, password = unquote(url.username or ""), unquote(url.password or "")
    if len(user.encode()) > 255 or len(password.encode()) > 255 or (password and not user):
        raise ValueError("A proxy user and password are at most 255 bytes each")
    return {"host": host, "port": port, "user": user, "pass": password}


def _shown_proxy(stored: str) -> str:
    """A saved proxy for the settings page, its password left out."""
    try:
        p = parse_proxy(crypto.decrypt(stored))
    except (crypto.DecryptionError, ValueError):
        return "unreadable: set it again"
    auth = f"{p['user']}:•••@" if p["pass"] else f"{p['user']}@" if p["user"] else ""
    return f"socks5://{auth}{p['host']}:{p['port']}"


def network(ip: str) -> str:
    """What two machines behind one router share: the IPv4 address, or the IPv6 /64."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    return str(addr) if addr.version == 4 else str(ipaddress.ip_network(f"{addr}/64", strict=False))


class _ColdSelection(Exception):
    pass


def _invalidate(user_id: int) -> None:
    global _generation
    with _lock:
        _generation += 1
        _selected_cache.pop(int(user_id), None)


def _selected(user_id: int) -> list[tuple[int, str]]:
    """(host id, public IP) of the connectors the user picked."""
    user_id = int(user_id)
    with _lock:
        hit = _selected_cache.get(user_id)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        if _cache_only.get():
            raise _ColdSelection
        generation = _generation
    from .. import db

    rows = db.fetchall(
        "SELECT id, web_ip, web_proxy FROM user_hosts WHERE user_id=? AND auth_type='agent' AND disabled=0 "
        "AND web_egress=1 ORDER BY id",
        (user_id,),
    )
    picked = [(int(row["id"]), row["web_ip"] or "") for row in rows]
    proxies = {}
    for row in rows:
        if row["web_proxy"]:
            try:
                proxies[int(row["id"])] = crypto.decrypt(row["web_proxy"])
            except crypto.DecryptionError:
                proxies[int(row["id"])] = "!"  # unusable, so the machine is never used without it
    with _lock:
        # Never publish a read that raced a save, or publish picks without their proxies.
        if generation == _generation:
            if len(_selected_cache) > 4096:
                _selected_cache.clear()
            _selected_cache[user_id] = (time.monotonic() + _SELECTED_TTL, picked, proxies)
    return picked


def proxy(user_id: int, host_id: int) -> str:
    """The proxy URL a picked connector sends its requests through, '' for none."""
    _selected(user_id)
    hit = _selected_cache.get(int(user_id))
    return hit[2].get(int(host_id), "") if hit else ""


def available(user_id: int) -> bool:
    """Whether this user's chats get the web tools at all. Decided by what is
    set up, not by what is online, so the tool list does not change mid-chat."""
    return bool(_selected(user_id))


def _exit_key(user_id: int, host_id: int, ip: str, url: str) -> str:
    digest = hashlib.sha256(f"{ip}|{url}".encode()).hexdigest()[:32]
    return f"{user_id}:{host_id}:{digest}"


def _scope(user_id: int) -> str:
    """Cache-key prefix: what a user's connector fetched is that user's only,
    and only for the way out it took. Picking other machines or changing a
    proxy starts a fresh cache, so a page fetched without the proxy is never
    served once one is set."""
    user_id = int(user_id)
    route = ",".join(_exit_key(user_id, host_id, ip, proxy(user_id, host_id))
                     for host_id, ip in sorted(_selected(user_id)))
    return f"u{user_id}:{hashlib.sha256(route.encode()).hexdigest()[:16]}|"


def _ready(user_id: int, host_id: int) -> bool:
    from .. import agent_hub

    version = agent_hub.connector_version(user_id, host_id)
    return (
        agent_hub.is_online(user_id, host_id) and supports(version)
        and (not proxy(user_id, host_id) or supports(version, PROXY_VERSION))
    )


def pick(user_id: int) -> int:
    """The connector for the next request."""
    picked = _selected(user_id)
    if not picked:
        raise NoEgress(NOT_SET_UP)
    # One per network: machines behind the same public IP only stand in for
    # each other when one is offline.
    by_network: dict[str, int] = {}
    for host_id, ip in picked:
        key = network(ip) or f"#{host_id}"
        if key not in by_network and _ready(user_id, host_id):
            by_network[key] = host_id
    if not by_network:
        raise NoEgress(OFFLINE)
    turn = _turn[user_id] = (_turn.get(user_id, -1) + 1) % 1_000_000
    return list(by_network.values())[turn % len(by_network)]


def _cached(fn, user_id: int):
    # Snapshot the picks, exit and proxy together without ever doing SQL under the lock.
    token = _cache_only.set(True)
    try:
        with _lock:
            return fn(int(user_id))
    except _ColdSelection:
        return None
    finally:
        _cache_only.reset(token)


def scope(user_id: int) -> str | None:
    """Cache probes outside a request are misses when selection would require SQL."""
    route = _via.get()
    if route and route.via[0] == user_id:
        return route.scope
    return _cached(_scope, user_id)


def _route(user_id: int) -> _Route:
    host = pick(user_id)
    ip = dict(_selected(user_id))[host]
    url = proxy(user_id, host)
    return _Route((user_id, host), _exit_key(user_id, host, ip, url), _scope(user_id), url)


def enter(user_id: int) -> contextvars.Token:
    _selected(user_id)
    route = _cached(_route, user_id)
    if route is None:
        raise NoEgress(OFFLINE)
    return _via.set(route)


async def enter_async(user_id: int) -> contextvars.Token:
    route = _cached(_route, user_id)
    if route is None:
        await asyncio.to_thread(_selected, user_id)
        route = _cached(_route, user_id)
        if route is None:
            raise NoEgress(OFFLINE)
    return _via.set(route)


def leave(token: contextvars.Token) -> None:
    _via.reset(token)


@contextlib.asynccontextmanager
async def through_async(user_id: int):
    token = await enter_async(user_id)
    try:
        yield
    finally:
        leave(token)


@contextlib.contextmanager
def through(user_id: int):
    """Requests made inside leave the way this user's settings say."""
    token = enter(user_id)
    try:
        yield
    finally:
        leave(token)


def current() -> tuple[int, int] | None:
    """(user id, host id) of the connector this task sends through, None outside egress.through."""
    route = _via.get()
    return route.via if route else None


def key() -> str:
    """Names the exit a site sees, for state that follows an IP's reputation."""
    route = _via.get()
    return route.key if route else ""


_ERRORS = {
    "timed out": httpx.ReadTimeout,
    "agent timed out": httpx.ReadTimeout,
    "connect failed": httpx.ConnectError,
    "proxy failed": httpx.ConnectError,
    "tls failed": httpx.ConnectError,
    "invalid args": httpx.LocalProtocolError,
}


class _ConnectorBody(httpx.AsyncByteStream):
    def __init__(self, exchange):
        self._exchange = exchange

    def __aiter__(self):
        return self._exchange

    async def aclose(self) -> None:
        await self._exchange.aclose()


class ConnectorTransport(httpx.AsyncBaseTransport):
    """Sends each request through one connector's `http` op: the connector
    opens TLS to the IP given here, writes the request and relays the raw
    reply, which is parsed here. Only newer connectors may reuse a socket."""

    def __init__(self, user_id: int, host_id: int, max_bytes: int):
        self._user = int(user_id)
        self._host = int(host_id)
        self._max = int(max_bytes) + HEAD_ROOM
        self._slots = asyncio.Semaphore(MACHINE_CONCURRENCY)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.scheme != "https":
            raise httpx.UnsupportedProtocol("only https leaves through a connector", request=request)
        port = url.port or 443
        name = str(request.extensions.get("sni_hostname") or url.host)
        ip = url.host
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            addrs = await resolve_public(name, port)
            if not addrs:
                raise httpx.ConnectError("no public address", request=request) from None
            ip = addrs[0]
        if is_blocked_host(ip):
            raise httpx.ConnectError("not a public address", request=request)
        body = await request.aread()
        timeout = request.extensions.get("timeout") or {}
        budget = min(60.0, (timeout.get("connect") or 5.0) + (timeout.get("read") or 10.0) + HOP_SLACK)
        args = {
            "host": name, "ip": ip, "port": port,
            "max_bytes": self._max, "timeout_ms": int(budget * 1000),
        }
        route = _via.get()
        if route and route.via == (self._user, self._host):
            via = route.proxy
        else:
            # IP detection and standalone requests have no search route snapshot.
            await asyncio.to_thread(_selected, self._user)
            via = _cached(lambda uid: proxy(uid, self._host), self._user)
            if via is None:
                raise httpx.ConnectError("web route changed", request=request)
        if via:
            args["proxy"] = await self._proxy_args(via, request)
        exchange = self._exchange(request, body, args, budget)
        head = await anext(exchange)
        return httpx.Response(
            head.status_code, headers=list(head.headers), stream=_ConnectorBody(exchange),
            extensions={"http_version": b"HTTP/" + head.http_version}, request=request,
        )

    def _request(self, request: httpx.Request, body: bytes, args: dict) -> h11.Connection:
        from .. import agent_hub

        version = agent_hub.connector_version(self._user, self._host)
        if "proxy" in args and not supports(version, PROXY_VERSION):
            raise httpx.ConnectError("the connector is too old for a proxy", request=request)
        keep = (
            supports(version, KEEP_VERSION) and request.method == "GET" and not body and not request.url.userinfo
            and not any(h in request.headers for h in ("authorization", "proxy-authorization", "upgrade", "transfer-encoding"))
            and request.headers.get("connection", "keep-alive").strip().lower() == "keep-alive"
        )
        headers = [
            (k, v) for k, v in request.headers.raw
            if k.lower() not in (b"connection", b"transfer-encoding", b"content-length")
        ]
        headers.append((b"connection", b"keep-alive" if keep else b"close"))
        if body:
            headers.append((b"content-length", str(len(body)).encode()))
        conn = h11.Connection(h11.CLIENT)
        try:
            wire = conn.send(h11.Request(method=request.method, target=request.url.raw_path, headers=headers))
            if body:
                wire += conn.send(h11.Data(data=body))
            wire += conn.send(h11.EndOfMessage())
        except h11.LocalProtocolError as exc:
            raise httpx.LocalProtocolError(str(exc), request=request) from exc
        if len(wire) > REQUEST_MAX:
            raise httpx.LocalProtocolError("request too large for a connector", request=request)
        args["req"] = base64.b64encode(wire).decode("ascii")
        if keep:
            args["keep"] = True
        return conn

    async def _proxy_args(self, url: str, request: httpx.Request) -> dict:
        """The proxy as the connector takes it: an address, never a name to look up."""
        try:
            p = parse_proxy(url)
        except ValueError:
            raise httpx.ConnectError("the saved proxy is not usable", request=request) from None
        try:
            ip = str(ipaddress.ip_address(p["host"].strip("[]")))
        except ValueError:
            # A name is looked up here, like a site's, and must be public; an
            # address may be a proxy on the machine's own network.
            addrs = await resolve_public(p["host"], p["port"])
            if not addrs:
                raise httpx.ConnectError("the proxy has no public address", request=request) from None
            ip = addrs[0]
        return {"ip": ip, "port": p["port"], "user": p["user"], "pass": p["pass"]}

    async def _exchange(self, request: httpx.Request, body: bytes, args: dict, budget: float):
        from .. import agent_hub
        from ..hosts import HostError

        pending = bytearray()
        left = self._max
        broken = ""
        loop = asyncio.get_running_loop()
        ready = None
        conn = None

        async def send():
            nonlocal conn
            # Check the live version in the task dispatching the job, after any slot wait.
            conn = self._request(request, body, args)
            return await agent_hub.call(self._user, self._host, "http", args, timeout=budget + 2.0, on_chunk=on_chunk)

        def on_chunk(stream: str, data: str) -> None:
            nonlocal left, broken
            if stream != "b64" or broken:
                return
            room = min(left, PENDING_MAX - len(pending))
            try:
                if len(data) > 4 * ((room + 2) // 3):
                    raise ValueError
                raw = base64.b64decode(data, validate=True)
                if not raw or len(raw) > room:
                    raise ValueError
                pending.extend(raw)
                left -= len(raw)
            except (binascii.Error, ValueError):
                broken = "bad or oversized chunk from the connector"
            if ready is not None and not ready.done():
                ready.set_result(None)

        async with self._slots:
            call = asyncio.create_task(send())
            try:
                while True:
                    event = conn.next_event() if conn is not None else h11.NEED_DATA
                    if event is h11.NEED_DATA:
                        if broken:
                            raise httpx.RemoteProtocolError(broken, request=request)
                        if pending:
                            conn.receive_data(pending[:READ_CHUNK])
                            del pending[:READ_CHUNK]
                        elif not call.done():
                            ready = loop.create_future()
                            await asyncio.wait({call, ready}, return_when=asyncio.FIRST_COMPLETED)
                        else:
                            result = call.result()
                            if not result.get("ok"):
                                error = str(result.get("error") or "read failed")
                                raise _ERRORS.get(error, httpx.ReadError)(error, request=request)
                            if result.get("out") != "eof":
                                raise httpx.RemoteProtocolError("incomplete response", request=request)
                            conn.receive_data(b"")
                    elif isinstance(event, h11.Response):
                        yield event
                    elif isinstance(event, h11.Data):
                        yield bytes(event.data)
                    elif isinstance(event, h11.EndOfMessage):
                        # Let a result already following the last frame settle before cancel.
                        if not call.done():
                            await asyncio.sleep(0)
                        return
                    elif not isinstance(event, h11.InformationalResponse):
                        raise httpx.RemoteProtocolError("unexpected response", request=request)
            except h11.RemoteProtocolError as exc:
                raise httpx.RemoteProtocolError(str(exc), request=request) from exc
            except HostError as exc:
                raise _ERRORS.get(str(exc.detail), httpx.ConnectError)(str(exc.detail), request=request) from exc
            finally:
                # Also runs on a redirect, unsupported content or a reader's own cap.
                call.cancel()
                await asyncio.gather(call, return_exceptions=True)


def machines(user_id: int) -> list[dict]:
    """The user's connectors, for Settings › Web search."""
    from .. import agent_hub, db

    rows = db.fetchall(
        "SELECT id, alias, agent_version, web_egress, web_ip, web_proxy FROM user_hosts "
        "WHERE user_id=? AND auth_type='agent' AND disabled=0 ORDER BY alias",
        (int(user_id),),
    )
    out = []
    for row in rows:
        host_id = int(row["id"])
        online = agent_hub.is_online(user_id, host_id)
        version = agent_hub.connector_version(user_id, host_id) or row["agent_version"] or ""
        out.append({
            "id": host_id, "alias": row["alias"], "selected": bool(row["web_egress"]), "online": online,
            "version": version, "supported": supports(version), "ip": row["web_ip"] or "",
            "network": network(row["web_ip"] or ""),
            "proxy": _shown_proxy(row["web_proxy"]) if row["web_proxy"] else "",
            "proxy_supported": supports(version, PROXY_VERSION),
        })
    return out


def overview(user_id: int) -> dict:
    """Settings › Web search: the connectors by the network they share, with how each engine fares on each."""
    from . import health

    groups: dict[str, list[dict]] = {}
    found = machines(user_id)
    engines = health.machine_stats([m["id"] for m in found])
    for machine in found:
        machine["engines"] = engines.get(machine["id"], [])
        groups.setdefault(machine["network"], []).append(machine)
    return {
        "available": available(user_id),
        "min_version": ".".join(map(str, MIN_VERSION)),
        "proxy_version": ".".join(map(str, PROXY_VERSION)),
        # Networks with a known IP first; the not-yet-read ones last.
        "groups": [{"network": net, "machines": groups[net]} for net in sorted(groups, key=lambda n: (not n, n))],
    }


def save(user_id: int, host_ids: list[int], proxies: dict[int, str] | None = None) -> None:
    """The picked connectors, and for any of them a proxy URL to set ('' removes
    it). ValueError, with nothing saved, for a bad URL or an unpicked machine."""
    from .. import db

    wanted = {int(h) for h in host_ids}
    proxies = {int(h): str(url or "").strip() for h, url in (proxies or {}).items()}
    if set(proxies) - wanted:
        raise ValueError("A proxy works only on a machine picked for web search")
    for url in proxies.values():
        if url:
            parse_proxy(url)
    with db.tx() as conn:
        for row in conn.execute(
            "SELECT id, web_egress FROM user_hosts WHERE user_id=? AND auth_type='agent'", (int(user_id),)
        ).fetchall():
            host_id = int(row["id"])
            on = 1 if host_id in wanted else 0
            if on != int(row["web_egress"] or 0):
                conn.execute("UPDATE user_hosts SET web_egress=? WHERE id=?", (on, host_id))
            if host_id in proxies:
                url = proxies[host_id]
                conn.execute("UPDATE user_hosts SET web_proxy=? WHERE id=?", (crypto.encrypt(url) if url else "", host_id))
    _invalidate(user_id)


async def detect_ip(user_id: int, host_id: int) -> str:
    """The public IP sites see from this connector, '' if it could not be read."""
    from .client import CappedTransport

    async with httpx.AsyncClient(
        transport=CappedTransport(4096, inner=ConnectorTransport(user_id, host_id, 4096)),
        timeout=httpx.Timeout(6.0, connect=3.0),
    ) as client:
        for url in _IP_ECHO:
            try:
                resp = await client.get(url, headers={"Accept": "text/plain", "Accept-Encoding": "identity"})
                addr = ipaddress.ip_address(resp.text.strip())
            except (httpx.HTTPError, ValueError):
                continue
            if resp.status_code == 200 and addr.is_global:
                return str(addr)
    return ""


async def detect(user_id: int) -> None:
    """Read and store the public IP of every connector that can be asked."""
    from .. import db

    def candidates():
        return [m["id"] for m in machines(user_id) if _ready(user_id, m["id"])]

    def store(updates):
        with db.tx() as conn:
            conn.executemany("UPDATE user_hosts SET web_ip=? WHERE id=? AND user_id=?", updates)
        _invalidate(user_id)

    ready = await asyncio.to_thread(candidates)
    found = await asyncio.gather(*(detect_ip(user_id, host_id) for host_id in ready))
    updates = [(ip, host_id, int(user_id)) for host_id, ip in zip(ready, found) if ip]
    if updates:
        await asyncio.to_thread(store, updates)
