from __future__ import annotations

import http.cookiejar
import logging
import zlib

import httpx

from . import egress

logger = logging.getLogger(__name__)

CLIENT_DEFAULT_TIMEOUT = httpx.Timeout(10.0, connect=1.5)
TIMEOUT_WIKI = httpx.Timeout(2.0, connect=1.5)
TIMEOUT_DDG = httpx.Timeout(5.0, connect=1.5)
TIMEOUT_FETCH = httpx.Timeout(8.0, connect=3.0)
# Yahoo puts its first result 260-370 KB into the page, after inline CSS/JS.
PROVIDER_BODY_MAX = 1_048_576
# Hard ceiling on what one response may put in memory, decoded. Callers keep
# their own smaller caps; this one guards the paths that buffer (client.get)
# and compressed bodies, which httpx would otherwise inflate without limit.
TRANSPORT_BODY_MAX = 1_048_576

# Replace the pair rather than clearing its jar: outstanding requests still
# belong to the old exit and may receive more cookies.
_connector_clients: dict[tuple[int, int], tuple[httpx.AsyncClient, httpx.AsyncClient, str]] = {}
CONNECTOR_CLIENTS_MAX = 256


class _NoCookies(http.cookiejar.CookieJar):
    # httpx wraps whatever it is given in a fresh Cookies object, so only the
    # underlying jar's behaviour survives: never store, never send.
    def extract_cookies(self, response, request) -> None:
        return

    def set_cookie(self, cookie) -> None:
        return

    def add_cookie_header(self, request) -> None:
        return


class _CappedStream(httpx.AsyncByteStream):
    def __init__(self, inner, max_bytes: int, decoder, *, deflate: bool = False):
        self._inner = inner
        self._max = max_bytes
        self._decoder = decoder
        self._deflate = deflate

    async def __aiter__(self):
        sent = received = 0
        first = True
        prefix = b""
        async for chunk in self._inner:
            received += len(chunk)
            if self._decoder is not None and received > self._max:
                raise httpx.DecodingError("compressed response exceeds byte limit")
            if self._decoder is None:
                chunk = chunk[: self._max - sent]
                if chunk:
                    sent += len(chunk)
                    yield chunk
                if sent >= self._max:
                    return
                continue
            while chunk:
                if self._decoder.eof:
                    if self._deflate:
                        raise httpx.DecodingError("trailing deflate data")
                    self._decoder = zlib.decompressobj(zlib.MAX_WBITS | 16)
                if first and self._deflate:
                    # zlib needs two bytes to reject a raw deflate stream.
                    chunk = prefix + chunk
                    if len(chunk) < 2:
                        prefix = chunk
                        break
                try:
                    # max_length bounds the inflated output of this chunk.
                    decoded = self._decoder.decompress(chunk, self._max - sent + 1)
                except zlib.error as exc:
                    if not (first and self._deflate):
                        raise httpx.DecodingError("invalid compressed response") from exc
                    self._decoder = zlib.decompressobj(-zlib.MAX_WBITS)
                    try:
                        decoded = self._decoder.decompress(chunk, self._max - sent + 1)
                    except zlib.error as exc:
                        raise httpx.DecodingError("invalid deflate response") from exc
                first = False
                if sent + len(decoded) > self._max:
                    if sent < self._max:
                        yield decoded[: self._max - sent]
                    return
                if decoded:
                    sent += len(decoded)
                    yield decoded
                # Another gzip member may start in this same wire chunk.
                chunk = self._decoder.unused_data
        if self._decoder is not None and not self._decoder.eof:
            raise httpx.DecodingError("incomplete compressed response")

    async def aclose(self) -> None:
        await self._inner.aclose()


class CappedTransport(httpx.AsyncBaseTransport):
    """Stops every response body at max_bytes and inflates gzip/deflate
    itself, bounded, so a decompression bomb never reaches httpx's decoder.
    Other encodings are refused."""

    def __init__(self, max_bytes: int = TRANSPORT_BODY_MAX, inner: httpx.AsyncBaseTransport | None = None):
        self._inner = inner or httpx.AsyncHTTPTransport()
        self._max = max_bytes

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        resp = await self._inner.handle_async_request(request)
        enc = resp.headers.get("content-encoding", "").strip().lower()
        if enc in ("", "identity"):
            decoder = None
        elif enc in ("gzip", "x-gzip", "deflate"):
            decoder = zlib.decompressobj(zlib.MAX_WBITS | 32)
        else:
            await resp.aclose()
            raise httpx.DecodingError(f"unsupported content-encoding {enc[:20]}", request=request)
        headers = [(k, v) for k, v in resp.headers.raw if k.lower() not in (b"content-encoding", b"content-length")]
        return httpx.Response(
            resp.status_code,
            headers=headers,
            stream=_CappedStream(resp.stream, self._max, decoder, deflate=enc == "deflate"),
            extensions=resp.extensions,
            request=request,
        )

    async def aclose(self) -> None:
        await self._inner.aclose()


def _new_client(*, cookies, max_bytes: int = TRANSPORT_BODY_MAX, reuse: bool = True, inner=None) -> httpx.AsyncClient:
    # gzip/deflate are inflated by CappedTransport under max_bytes, so
    # compression is safe to ask for and cuts transfer roughly tenfold.
    if inner is None and not reuse:
        inner = httpx.AsyncHTTPTransport(limits=httpx.Limits(max_keepalive_connections=0))
    return httpx.AsyncClient(
        timeout=CLIENT_DEFAULT_TIMEOUT,
        follow_redirects=False,
        http2=False,
        cookies=cookies,
        headers={"Accept-Encoding": "gzip, deflate"},
        transport=CappedTransport(max_bytes, inner=inner),
    )


def _new_fetch_client(inner=None) -> httpx.AsyncClient:
    from .extract import PDF_MAX_BYTES

    # fetch_url streams and caps each document itself (HTML/text and PDF
    # limits differ); this is the outer bound. Requests go to a pinned IP, so
    # the pool would key connections by IP and hand a TLS session opened for
    # one site to another site behind the same CDN address (HTTP 421
    # Misdirected Request): no keep-alive for page reads.
    return _new_client(cookies=_NoCookies(), max_bytes=PDF_MAX_BYTES + 1, reuse=False, inner=inner)


def _connector(via: tuple[int, int]) -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
    pair = _connector_clients.get(via)
    key = egress.key()
    if pair is None or pair[2] != key:
        from .extract import PDF_MAX_BYTES

        if pair is None and len(_connector_clients) >= CONNECTOR_CLIENTS_MAX:
            # No sockets behind these clients: dropping one needs no aclose.
            _connector_clients.pop(next(iter(_connector_clients)))
        pair = _connector_clients[via] = (
            _new_client(cookies=httpx.Cookies(), inner=egress.ConnectorTransport(*via, TRANSPORT_BODY_MAX)),
            _new_fetch_client(egress.ConnectorTransport(*via, PDF_MAX_BYTES + 1)),
            key,
        )
    return pair[0], pair[1]


def _via() -> tuple[int, int]:
    via = egress.current()
    if via is None:
        # Web requests leave only through a user's connector, never from this server.
        raise egress.NoEgress(egress.NOT_SET_UP)
    return via


def get_client() -> httpx.AsyncClient:
    """The search client over the current task's connector (inside egress.through)."""
    return _connector(_via())[0]


def get_fetch_client() -> httpx.AsyncClient:
    """The page-read client over the current task's connector (inside egress.through)."""
    return _connector(_via())[1]


async def read_limited(resp, *, max_bytes: int = PROVIDER_BODY_MAX) -> str:
    aiter = getattr(resp, "aiter_bytes", None)
    if callable(aiter):
        buf = bytearray()
        async for chunk in resp.aiter_bytes(chunk_size=8192):
            room = max_bytes - len(buf)
            if room <= 0:
                break
            buf.extend(chunk[:room])
            if len(chunk) > room:
                break
        return bytes(buf).decode("utf-8", errors="replace")
    text = getattr(resp, "text", None)
    if isinstance(text, str):
        return text[:max_bytes]
    raw = getattr(resp, "content", b"") or b""
    if isinstance(raw, str):
        return raw[:max_bytes]
    return bytes(raw)[:max_bytes].decode("utf-8", errors="replace")


def decompress_limited(raw: bytes, *, max_plain: int) -> tuple[bytes, bool]:
    if not raw:
        return b"", False
    dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        out = dec.decompress(raw, max_plain + 1)
    except zlib.error:
        return raw[:max_plain], len(raw) > max_plain
    truncated = len(out) > max_plain or bool(dec.unconsumed_tail)
    return out[:max_plain], truncated
