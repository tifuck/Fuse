"""The network rules for user endpoints (app/endpoints.py).

A user endpoint is an address a user typed, so it is checked where Fuse
connects, not only when it was saved: https only, no credentials or query in
the address, port 443 or 1024-65535, never this server's own name, and every
address the name resolves to must be public. The connection goes to the
address just checked, with TLS still verifying the certificate against the
name (sni_hostname), so a name that pointed somewhere public when it was saved
and at 10.0.0.x later is refused. No redirects, no cookies, no proxy from the
environment, bounded bodies.
"""
from __future__ import annotations

import asyncio
import re
import weakref
from collections import OrderedDict
from urllib.parse import urlparse, urlunparse

import httpx

from ..config import settings
from ..search import ssrf
from ..search.client import CappedTransport
from .http_pool import no_cookies

URL_MAX = 500
CATALOG_BYTES = 1_048_576
CHAT_BYTES = 64 * 1_048_576
MAX_HEADERS = 8
HEADER_VALUE_MAX = 4096
_HEADER_NAME = re.compile(r"^[A-Za-z0-9-]{1,64}$")
_PATH = re.compile(r"^[A-Za-z0-9._~/-]*$")
# Fuse sets these itself, or they change how a request is framed or routed.
_RESERVED = frozenset({
    "host", "content-length", "content-type", "transfer-encoding", "connection", "upgrade", "te", "trailer",
    "keep-alive", "accept-encoding", "expect", "forwarded", "via",
})
_RESERVED_PREFIXES = ("proxy-", "x-forwarded-", "sec-")


class EndpointError(ValueError):
    """What is wrong with an endpoint's settings, worded for its owner."""


def _own_hosts() -> set[str]:
    out = set()
    for raw in [settings.public_base_url, *settings.trusted_hosts.split(",")]:
        raw = raw.strip()
        host = ssrf.host_of(raw if "://" in raw else "https://" + raw) if raw else ""
        if host:
            out.add(host)
    return out


def clean_url(raw: str) -> str:
    """The base URL as stored. Checks its form and the host's name; the
    addresses it resolves to are checked by public_addresses and on connect."""
    url = (raw or "").strip()
    if not url or len(url) > URL_MAX:
        raise EndpointError("Enter the server's address, starting with https://.")
    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError:
        raise EndpointError("That address is not valid.") from None
    if parsed.scheme != "https":
        raise EndpointError("The address must start with https:// (a valid certificate is required).")
    if parsed.username or parsed.password:
        raise EndpointError("Remove the name and password from the address; add the key under Sign-in instead.")
    if parsed.query or parsed.fragment or parsed.params:
        raise EndpointError("Remove the ?... or #... part from the address.")
    host = ssrf.ascii_host(parsed.hostname or "")
    if not host or ssrf.is_blocked_host(host):
        raise EndpointError("That address is on a private or local network. Use a public https address.")
    if port is not None and port != 443 and not 1024 <= port <= 65535:
        raise EndpointError("Use port 443, or a port from 1024 to 65535.")
    if host in _own_hosts():
        raise EndpointError("That is this server's own address.")
    if not ssrf.domain_allowed(host, whitelist=[]):
        raise EndpointError("This server does not allow that domain.")
    path = re.sub(r"/{2,}", "/", parsed.path or "").rstrip("/")
    if len(path) > 200 or not _PATH.match(path):
        raise EndpointError("The path after the host may use letters, digits and . _ ~ / - only.")
    return urlunparse(("https", ssrf._netloc(host, port, "https"), path, "", "", ""))


async def public_addresses(url: str) -> list[str]:
    """The addresses Fuse would connect to, [] unless every one is public."""
    parsed = urlparse(url)
    return await asyncio.to_thread(ssrf.public_ips, ssrf.ascii_host(parsed.hostname or ""), parsed.port or 443)


def clean_headers(items) -> list[dict]:
    """[{name, value, secret}] checked: at most MAX_HEADERS, token names that
    Fuse does not set itself, one-line printable values. Empty rows go."""
    if not isinstance(items, list):
        raise EndpointError("Invalid headers.")
    out: list[dict] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise EndpointError("Invalid headers.")
        name = str(item.get("name") or "").strip()
        value = str(item.get("value") or "")
        if not name and not value.strip():
            continue
        if not _HEADER_NAME.match(name):
            raise EndpointError("Header names may use letters, digits and hyphens only.")
        low = name.lower()
        if low in _RESERVED or low.startswith(_RESERVED_PREFIXES):
            raise EndpointError(f"Fuse sets {name} itself; choose another header.")
        if low in seen:
            raise EndpointError(f"{name} is listed twice.")
        value = value.strip()
        if len(value) > HEADER_VALUE_MAX or any(not (32 <= ord(ch) < 127 or ch == "\t") for ch in value):
            raise EndpointError(f"The value of {name} must be one line of plain characters, at most {HEADER_VALUE_MAX}.")
        seen.add(low)
        out.append({"name": name, "value": value, "secret": bool(item.get("secret"))})
    if len(out) > MAX_HEADERS:
        raise EndpointError(f"Use at most {MAX_HEADERS} headers.")
    return out


class _PinnedTransport(httpx.AsyncBaseTransport):
    """Connects to an address of the request's host that it just checked.
    One connection pool per host name, so a connection opened (and its
    certificate checked) for one endpoint never carries another's request."""

    MAX_HOSTS = 256

    def __init__(self):
        self._pools: OrderedDict[str, httpx.AsyncHTTPTransport] = OrderedDict()

    def _pool(self, host: str) -> httpx.AsyncHTTPTransport:
        pool = self._pools.pop(host, None) or httpx.AsyncHTTPTransport(
            limits=httpx.Limits(max_connections=None, max_keepalive_connections=8))
        self._pools[host] = pool
        while len(self._pools) > self.MAX_HOSTS:
            # shortcut: an evicted pool is dropped, not closed (a stream may still use it); fine at this size.
            self._pools.popitem(last=False)
        return pool

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        host = ssrf.ascii_host(url.host)
        if url.scheme != "https" or not host:
            raise httpx.ConnectError("user endpoints are https only", request=request)
        ips = await asyncio.to_thread(ssrf.public_ips, host, url.port or 443)
        if not ips:
            raise httpx.ConnectError("endpoint address is not public", request=request)
        # The Host header was set from the name when the request was built.
        request.url = httpx.URL(ssrf.pin_https_url(str(url), ips[0]))
        request.extensions = {**request.extensions, "sni_hostname": host}
        return await self._pool(host).handle_async_request(request)

    async def aclose(self) -> None:
        pools, self._pools = list(self._pools.values()), OrderedDict()
        for pool in pools:
            await pool.aclose()


_clients: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()


def client(timeout, *, max_bytes: int) -> httpx.AsyncClient:
    """The shared client for this loop, timeout and body cap. Never close it."""
    t = httpx.Timeout(timeout)
    key = (t.connect, t.read, t.write, t.pool, max_bytes)
    per_loop = _clients.setdefault(asyncio.get_running_loop(), {})
    found = per_loop.get(key)
    if found is None or found.is_closed:
        found = per_loop[key] = httpx.AsyncClient(
            transport=CappedTransport(max_bytes, inner=_PinnedTransport()), timeout=t,
            follow_redirects=False, trust_env=False, cookies=no_cookies())
    return found
