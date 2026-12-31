import asyncio
import heapq
import hmac
import logging
import re
import secrets
import threading
import time
from collections import defaultdict
from urllib.parse import urlparse

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from .config import settings

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
_DUMMY_CSRF = secrets.token_urlsafe(32)


def client_ip(request: Request) -> str:
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def ensure_csrf(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(32)
        request.session["csrf"] = tok
    return tok


async def csrf_guard(request: Request) -> None:
    if request.method in SAFE_METHODS:
        return
    token = request.headers.get("x-csrf-token") or ""
    if not token:
        ctype = request.headers.get("content-type") or ""
        if ctype.startswith("application/x-www-form-urlencoded") or ctype.startswith("multipart/form-data"):
            form = await request.form()
            token = str(form.get("csrf_token") or "")
    expected = request.session.get("csrf") or ""
    if not expected or not token or not hmac.compare_digest(str(token).encode(), str(expected).encode()):
        # Compare against a dummy so missing tokens still do some work.
        hmac.compare_digest(_DUMMY_CSRF, _DUMMY_CSRF)
        if request.url.path in ("/login", "/register") and request.session.get("uid"):
            # A repeated submit: the first one signed in and rotated the
            # token this form carries. Nothing is processed; go to the app.
            raise HTTPException(303, headers={"Location": "/chat"})
        raise HTTPException(403, "CSRF")


class RateLimiter:
    # Hard cap on tracked keys: past it the expired ones go, then the ones
    # closest to expiry, so unauthenticated keys cannot grow memory unbounded.
    MAX_KEYS = 100_000

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = defaultdict(list)
        self._expires: dict[str, float] = {}
        self._next_cleanup = 0.0

    def allow(self, key: str, limit: int, window: float) -> bool:
        now = time.monotonic()
        cutoff = now - window
        with self._lock:
            stamps = [t for t in self._hits[key] if t > cutoff][-max(limit, 1):]
            if len(stamps) >= limit:
                self._hits[key] = stamps
                self._expires.setdefault(key, now + window)
                return False
            stamps.append(now)
            self._hits[key] = stamps
            self._expires[key] = now + window
            if len(self._hits) > 8192 and now >= self._next_cleanup:
                self._next_cleanup = now + 60
                self._drop([k for k, expiry in self._expires.items() if expiry <= now])
            if len(self._hits) > self.MAX_KEYS:
                excess = len(self._hits) - self.MAX_KEYS * 9 // 10
                if excess > 0:
                    self._drop(heapq.nsmallest(excess, self._expires, key=self._expires.__getitem__))
            return True

    def _drop(self, keys) -> None:
        for k in keys:
            self._hits.pop(k, None)
            self._expires.pop(k, None)

    def retry_after(self, key: str, limit: int, window: float) -> float:
        """Seconds until allow(key, limit, window) would admit one more."""
        cutoff = time.monotonic() - window
        with self._lock:
            stamps = [t for t in self._hits.get(key, ()) if t > cutoff]
        if len(stamps) < limit:
            return 0.0
        return max(0.0, stamps[len(stamps) - limit] - cutoff)


limiter = RateLimiter()


class MaxBodyMiddleware:
    # The whole body must arrive within READ_TIMEOUT plus a second per MIN_RATE
    # bytes the route allows, so a trickling client cannot hold its buffer open.
    READ_TIMEOUT = 30
    MIN_RATE = 65_536
    # Raw bytes held through the handler, before JSON and attachment expansion.
    BUFFER_BUDGET = 128 << 20

    def __init__(self, app) -> None:
        self.app = app
        self.buffered = 0

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or ""
        method = (scope.get("method") or "").upper()
        limit = settings.max_body_bytes
        backup = path == "/settings/chat-backup" and method == "POST" and [
            value for name, value in scope["headers"] if name.lower() == b"content-type"
        ] == [b"application/zip"]
        if backup:
            from .chat_backup import MAX_BYTES
            limit = MAX_BYTES
        if path.startswith("/chat/") and method in {"POST", "PATCH", "PUT"}:
            limit = max(limit, settings.chat_body_bytes)
        raw_values = [value for name, value in scope.get("headers", []) if name.lower() == b"content-length"]
        if raw_values:
            if len(raw_values) != 1:
                await Response("Invalid Content-Length", status_code=400)(scope, receive, send)
                return
            try:
                raw = raw_values[0].decode("ascii")
                n = int(raw)
            except (UnicodeDecodeError, ValueError):
                await Response("Invalid Content-Length", status_code=400)(scope, receive, send)
                return
            if n < 0:
                await Response("Invalid Content-Length", status_code=400)(scope, receive, send)
                return
            if n > limit:
                await Response("Payload too large", status_code=413)(scope, receive, send)
                return

        if backup:
            # This route authenticates first, then enforces the byte limit and
            # timeout while streaming to disk instead of buffering in memory.
            await self.app(scope, receive, send)
            return

        # Reserve known lengths before reading. Chunked transfers grow their
        # reservation as bytes arrive. Never wait while holding a partial body.
        reserved = n if raw_values else 0
        if self.buffered + reserved > self.BUFFER_BUDGET:
            await self._busy(scope, receive, send)
            return
        self.buffered += reserved
        body = bytearray()
        try:
            async with asyncio.timeout(self.READ_TIMEOUT + limit / self.MIN_RATE):
                while True:
                    message = await receive()
                    if message["type"] == "http.disconnect":
                        return
                    chunk = message.get("body", b"")
                    if len(body) + len(chunk) > limit:
                        await Response("Payload too large", status_code=413)(scope, receive, send)
                        return
                    grow = len(body) + len(chunk) - reserved
                    if grow > 0:
                        if self.buffered + grow > self.BUFFER_BUDGET:
                            await self._busy(scope, receive, send)
                            return
                        self.buffered += grow
                        reserved += grow
                    body.extend(chunk)
                    if not message.get("more_body", False):
                        break
        except TimeoutError:
            await Response("Request body timed out", status_code=408)(scope, receive, send)
        else:
            replay = {"type": "http.request", "body": bytes(body), "more_body": False}
            del body, chunk, message

            async def replay_receive():
                nonlocal replay
                if replay is not None:
                    message, replay = replay, None
                    return message
                return await receive()

            await self.app(scope, replay_receive, send)
        finally:
            self.buffered -= reserved

    async def _busy(self, scope, receive, send):
        await Response("Request buffers busy", status_code=503, headers={"Retry-After": "1"})(scope, receive, send)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        mic = "(self)" if settings.speech_enabled or settings.call_enabled else "()"
        response.headers.setdefault("Permissions-Policy", f"camera=(), microphone={mic}, geolocation=()")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; "
            # Inline <script type="speculationrules"> only (nav prefetch), not inline JS.
            "script-src 'self' 'inline-speculation-rules'; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            # 'self' for the bundled faces; gstatic for fonts picked in Appearance.
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'",
        )
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        path = request.url.path
        if not path.startswith("/static"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response


_BLOCKED_HOSTS = {
    "169.254.169.254",
    "metadata.google.internal",
    "metadata",
}


def allowed_base_url(url: str, *, allow_private: bool = False) -> bool:
    """A provider base URL Fuse may send requests (and keys) to.

    allow_private: only for URLs an admin sets on a site source (a llama.cpp
    server on the LAN); anything else must be https to a host whose every
    address is public, so a user cannot point Fuse at the network it runs on."""
    url = (url or "").strip()
    if not url or len(url) > 500:
        return False
    try:
        p = urlparse(url)
    except Exception:
        return False
    if p.scheme not in ("http", "https"):
        return False
    host = (p.hostname or "").lower().rstrip(".")
    if not host or host in _BLOCKED_HOSTS or host.endswith(".internal"):
        return False
    if host.startswith("169.254."):
        return False
    if allow_private:
        return True
    from .search import ssrf

    if p.scheme != "https" or p.username is not None or p.password is not None:
        return False
    try:
        port = p.port or 443
    except ValueError:
        return False
    return bool(ssrf.public_ips(ssrf.ascii_host(host), port))


def safe_verify_url(url: str) -> str:
    url = (url or "").strip()
    if not url or len(url) > 2048 or "\\" in url:
        return ""
    try:
        p = urlparse(url)
    except Exception:
        return ""
    if p.scheme != "https" or p.username is not None or p.password is not None:
        return ""
    host = (p.hostname or "").lower().rstrip(".")
    if host in ("grok.com", "x.ai") or host.endswith(".grok.com") or host.endswith(".x.ai"):
        return url
    if host in ("devin.ai", "app.devin.ai") or host.endswith(".devin.ai"):
        return url
    if host in ("kimi.ai", "kimi.com") or host.endswith(".kimi.ai") or host.endswith(".kimi.com"):
        return url
    if host in ("xiaomimimo.com", "platform.xiaomimimo.com", "mimo.mi.com") or host.endswith(".xiaomimimo.com"):
        return url
    if host in ("claude.ai", "claude.com", "platform.claude.com") or host.endswith(".claude.ai") or host.endswith(".claude.com"):
        return url
    if host == "cursor.com" or host.endswith(".cursor.com"):
        return url
    if host == "nano-gpt.com" or host.endswith(".nano-gpt.com"):
        return url
    if host == "accounts.google.com":
        return url
    return ""


# One-time secrets that travel in URLs: connector install codes (/i/<code>),
# invite and setup tokens, OAuth callback codes/state and the Xiaomi login
# blob (u=). Anyone who can read the journal or a log shipper must not get them.
_SECRET_PATH = re.compile(r"^/i/[^?]*")
_TERMINAL_PATH = re.compile(r"^/terminal/sessions/[^/?]+")
_SECRET_QUERY = re.compile(r"([?&](?:invite|setup|code|state|token|u)=)[^&]*", re.IGNORECASE)


def redact_url(path: str) -> str:
    path = _TERMINAL_PATH.sub("/terminal/sessions/[redacted]", _SECRET_PATH.sub("/i/[redacted]", path))
    return _SECRET_QUERY.sub(r"\1[redacted]", path)


class AccessLogRedactor(logging.Filter):
    """For uvicorn.access, whose args are (client, method, path, http, status)."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str):
            record.args = (*args[:2], redact_url(args[2]), *args[3:])
        return True
