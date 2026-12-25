from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import secrets
import threading
import time
from collections import Counter
from urllib.parse import urlencode, urlsplit

import itsdangerous
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import accounts, chat_themes, chats, hosts, skills, static_assets, stats, vault
from ..config import ROOT, settings
from ..crypto import decrypt, encrypt
from ..security import client_ip, ensure_csrf, limiter

templates = Jinja2Templates(directory=str(ROOT / "templates"))
_LOGO_DIR = ROOT / "static" / "logos"


def provider_logo_url(type_id: str) -> str:
    """The one URL every page uses for a provider's logo. The content hash in
    ?v= makes a replaced SVG a new URL, so no browser keeps showing the old
    mark from its cache; an unknown type falls back to a generic icon."""
    name = type_id if re.fullmatch(r"[a-z0-9_-]+", type_id or "") else ""
    path = _LOGO_DIR / f"{name}.svg"
    try:
        stat = path.stat()
    except OSError:
        return "/static/icon.svg"
    key = (name, stat.st_mtime_ns, stat.st_size)
    version = _logo_versions.get(key)
    if version is None:
        version = hashlib.sha256(path.read_bytes()).hexdigest()[:10]
        _logo_versions[key] = version
    return f"/static/logos/{name}.svg?v={version}"


_logo_versions: dict[tuple, str] = {}
templates.env.globals["provider_logo_url"] = provider_logo_url
# Content-versioned /static URLs (immutable caching); see app/static_assets.py.
templates.env.globals["asset"] = static_assets.asset_url
templates.env.globals["asset_preloads"] = static_assets.preloads
templates.env.globals["build_id"] = static_assets.build_id
templates.env.globals["chat_themes"] = chat_themes.chat_themes
templates.env.globals["chat_view_for"] = chat_themes.chat_view
templates.env.globals["tool_telemetry_enabled"] = lambda: bool(getattr(settings, "tool_telemetry_enabled", True))
# A stored UTC timestamp in the viewer's time zone (stats.display_zone).
templates.env.filters["when"] = stats.format_when
logger = logging.getLogger("app.web")
_notices: dict[int, str] = {}
_pool_flash: dict[int, tuple[str, str, str]] = {}
_KEY_REVEAL_TTL = 300
# Starlette re-signs the session cookie only when the session changes, so its
# max_age ran from sign-in and logged active users out after a week. Touching
# the session at most this often makes it a sliding expiry.
_SESSION_REFRESH_S = 3600

def current_user(request: Request):
    uid = request.session.get("uid")
    if not uid:
        return None
    user = accounts.session_user(request.session)
    if not user:
        request.session.clear()
        return None
    now = int(time.time())
    if now - int(request.session.get("seen") or 0) >= _SESSION_REFRESH_S:
        request.session["seen"] = now
    return user


def _vault_cookie_args():
    return {
        "key": vault.KEEP_COOKIE,
        "max_age": vault.KEEP_SECONDS,
        "httponly": True,
        "secure": True,
        "samesite": "lax",
        "path": "/",
    }


def _set_vault_cookie(response, request: Request, user_id: int):
    token = vault.issue_keep(user_id, request.session.get("sid") or "")
    if token:
        response.set_cookie(value=token, **_vault_cookie_args())
    return response


def _clear_vault_cookie(response):
    response.delete_cookie(vault.KEEP_COOKIE, path="/")
    return response


def restore_vault_keep(request: Request, user_id: int) -> None:
    if vault.unlocked(user_id):
        return
    token = request.cookies.get(vault.KEEP_COOKIE)
    if token:
        vault.restore_keep(user_id, token, request.session.get("sid") or "")


def safe_next(raw) -> str:
    """A same-site path to return to after sign-in; anything else is /chat."""
    raw = str(raw or "")
    parts = urlsplit(raw)
    if (not raw.startswith("/") or raw.startswith("//") or "\\" in raw or parts.scheme or parts.netloc
            or len(raw) > 2048 or any(ord(ch) < 32 for ch in raw)):
        return "/chat"
    return raw


def require_user(request: Request):
    user = current_user(request)
    if not user:
        # A deep link (an alert, a shared page) must survive the sign-in.
        target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if request.method != "GET" or safe_next(target) in ("/", "/chat"):
            return None, RedirectResponse("/login", status_code=303)
        return None, RedirectResponse("/login?" + urlencode({"next": target}), status_code=303)
    restore_vault_keep(request, user["id"])
    return user, None


def require_admin(request: Request):
    user, redir = require_user(request)
    if redir:
        return None, redir
    if not user["is_admin"]:
        return None, RedirectResponse("/", status_code=303)
    return user, None


def ctx(request: Request, user=None, **extra):
    data = {
        "request": request,
        "user": user if user is not None else current_user(request),
        "csrf_token": ensure_csrf(request),
    }
    data.update(extra)
    return data


def render(request: Request, name: str, user=None, status_code: int = 200, **extra):
    resp = templates.TemplateResponse(request, name, ctx(request, user, **extra), status_code=status_code)
    resp.headers["Cache-Control"] = "no-store"
    return resp


_AUTH_ACCOUNT_WINDOW = 900
# OWASP "Slow Down Online Guessing Attacks with Device Cookies": a browser
# that signed in to an account gets a signed cookie naming it, and its failed
# guesses count against that device only, so strangers who lock the account
# out cannot lock out its owner. Stateless: a nonce, signed with APP_SECRET.
DEVICE_COOKIE = "fuse_device"
_DEVICE_SECONDS = 365 * 86400


def _device_serializer():
    return itsdangerous.URLSafeTimedSerializer(str(settings.app_secret), salt="fuse.device-cookie")


def set_device_cookie(response, user_id: int):
    token = _device_serializer().dumps({"u": int(user_id), "n": secrets.token_urlsafe(16)})
    response.set_cookie(DEVICE_COOKIE, token, max_age=_DEVICE_SECONDS, httponly=True, secure=True,
                        samesite="lax", path="/")
    return response


def _device_nonce(request: Request, user_id) -> str:
    """The nonce of a valid device cookie issued for user_id, else ""."""
    token = request.cookies.get(DEVICE_COOKIE)
    if not token or user_id is None or len(token) > 512:
        return ""
    try:
        data = _device_serializer().loads(token, max_age=_DEVICE_SECONDS)
    except itsdangerous.BadData:
        return ""
    if not isinstance(data, dict) or data.get("u") != int(user_id) or not isinstance(data.get("n"), str):
        return ""
    return data["n"]


def _auth_account_key(account: str | int) -> str:
    if isinstance(account, int):
        return f"auth-user:{account}"
    return "auth-account:" + hashlib.sha256(account.strip().lower().encode()).hexdigest()


def _auth_bucket(request: Request, account: str | int, user_id) -> tuple[str, int]:
    """Where a failed guess counts: the device's own bucket when it presents a
    valid device cookie for this account, else the account's shared budget."""
    nonce = _device_nonce(request, user_id)
    if nonce:
        return "auth-device:" + hashlib.sha256(nonce.encode()).hexdigest(), settings.auth_rate_per_minute
    return _auth_account_key(account), settings.auth_rate_per_minute * 3


_checking: Counter[str] = Counter()
_check_lock = threading.Lock()


def _budget_full(key: str, limit: int, window: int) -> bool:
    remaining = limit - _checking[key]
    return remaining <= 0 or limiter.retry_after(key, remaining, window) > 0


def _check_credentials(check, *budgets: tuple[str, int, int]):
    """Return (user, limited). Reserve a guess while a worker verifies it, so
    parallel guesses cannot all pass the same remaining slot. Successes cost
    nothing against the failure budgets, even behind a shared address."""
    with _check_lock:
        if any(_budget_full(*budget) for budget in budgets):
            return None, True
        for key, _, _ in budgets:
            _checking[key] += 1
    failed = False
    try:
        user = check()
        failed = not user
        return user, False
    finally:
        with _check_lock:
            for key, limit, window in budgets:
                _checking[key] -= 1
                if not _checking[key]:
                    del _checking[key]
                if failed:
                    limiter.allow(key, limit, window)


def _login(request: Request, email: str, password: str):
    # A device cookie counts only for the account it was issued to.
    known = accounts.user_by_email(email) if request.cookies.get(DEVICE_COOKIE) else None
    key, budget = _auth_bucket(request, email, known["id"] if known else None)
    return _check_credentials(
        lambda: accounts.login(email, password),
        (f"auth:{client_ip(request)}", settings.auth_rate_per_minute, 60),
        (key, budget, _AUTH_ACCOUNT_WINDOW),
    )


def _auth_limited(request: Request, account: str | int = "", user_id=None) -> bool:
    """Registration, password changes and vault unlocks still cost one IP
    attempt each. Wrong passwords also use the account or device budget."""
    address = (f"auth:{client_ip(request)}", settings.auth_rate_per_minute, 60)
    with _check_lock:
        if _budget_full(*address) or not limiter.allow(*address):
            return True
        if not account:
            return False
        key, budget = _auth_bucket(request, account, user_id)
        return _budget_full(key, budget, _AUTH_ACCOUNT_WINDOW)


def _auth_failed(request: Request, account: str | int = "", user_id=None) -> None:
    """Record a wrong password against the device or the named account."""
    if account:
        key, budget = _auth_bucket(request, account, user_id)
        limiter.allow(key, budget, _AUTH_ACCOUNT_WINDOW)


def _public_base(request: Request) -> str:
    configured = (settings.public_base_url or "").rstrip("/")
    if configured:
        return configured + "/v1"
    return str(request.base_url).rstrip("/") + "/v1"


def _stash_key_reveal(request: Request, uid: int, raw: str) -> None:
    payload = json.dumps(
        {"uid": uid, "key": raw, "created_at": time.time(), "nonce": secrets.token_urlsafe(12)},
        separators=(",", ":"),
    )
    request.session["key_reveal"] = encrypt(payload)


def _peek_key_reveal(request: Request, uid: int) -> str | None:
    token = request.session.get("key_reveal") if request.query_params.get("created") == "1" else None
    if not isinstance(token, str):
        return None
    try:
        reveal = json.loads(decrypt(token))
        created_at = float(reveal.get("created_at"))
    except (json.JSONDecodeError, TypeError, ValueError, AttributeError):
        request.session.pop("key_reveal", None)
        return None
    if (
        not isinstance(reveal, dict)
        or reveal.get("uid") != uid
        or not isinstance(reveal.get("key"), str)
        or time.time() - created_at > _KEY_REVEAL_TTL
        or created_at > time.time() + 30
    ):
        request.session.pop("key_reveal", None)
        return None
    return reveal["key"]


def _invalid_json_constant(_value: str):
    raise ValueError("invalid JSON number")


_SURROGATE_RE = re.compile("[\ud800-\udfff]")


def _validate_json_unicode(value, depth: int = 0) -> None:
    if depth > 50:
        raise RecursionError
    if isinstance(value, str):
        if not value.isascii() and _SURROGATE_RE.search(value):
            raise UnicodeError("invalid Unicode surrogate")
    elif isinstance(value, float) and not math.isfinite(value):
        raise ValueError("invalid JSON number")
    elif isinstance(value, list):
        for item in value:
            _validate_json_unicode(item, depth + 1)
    elif isinstance(value, dict):
        for key, item in value.items():
            _validate_json_unicode(key, depth + 1)
            _validate_json_unicode(item, depth + 1)


def _json_body_limit(request: Request) -> int:
    path = request.url.path
    limit = settings.max_body_bytes
    if path.startswith("/chat/"):
        limit = max(limit, settings.chat_body_bytes)
    return limit


async def _json_object(request: Request) -> dict:
    from ..api import _LARGE_BODY

    body = await request.body()
    if len(body) > _json_body_limit(request):
        raise HTTPException(413, "Payload too large")
    if len(body) > _LARGE_BODY:
        return await asyncio.to_thread(_decode_object, body)
    return _decode_object(body)


def _decode_object(body: bytes) -> dict:
    try:
        raw = json.loads(body.decode("utf-8"), parse_constant=_invalid_json_constant)
        _validate_json_unicode(raw)
    except (json.JSONDecodeError, UnicodeDecodeError, UnicodeError, RecursionError, ValueError):
        raise HTTPException(400, "Invalid JSON") from None
    if not isinstance(raw, dict):
        raise HTTPException(400, "JSON body must be an object")
    return raw


def _chat_validation_error(exc: chats.ChatValidationError) -> HTTPException:
    return HTTPException(exc.status_code, exc.detail)


def vault_locked_json():
    return JSONResponse(
        {
            "error": {
                "type": "vault_locked",
                "code": 401,
                "message": "Unlock your machines with your account password.",
            }
        },
        status_code=401,
    )


def _skill_fail(exc: skills.SkillError):
    return JSONResponse(
        {"error": {"type": "skill", "code": exc.status_code, "message": exc.detail}},
        status_code=exc.status_code,
        headers={"Cache-Control": "no-store"},
    )


def _host_fail(exc: hosts.HostError):
    if exc.status_code == 401 and "vault" in str(exc.detail).lower():
        return vault_locked_json()
    return JSONResponse(
        {"error": {"type": "host", "code": exc.status_code, "message": exc.detail}},
        status_code=exc.status_code,
    )


def _host_http_error(exc: hosts.HostError) -> HTTPException:
    if exc.status_code == 401 and "vault" in str(exc.detail).lower():
        return HTTPException(
            status_code=401,
            detail={
                "error": {
                    "type": "vault_locked",
                    "code": 401,
                    "message": "Unlock your machines with your account password.",
                }
            },
        )
    return HTTPException(exc.status_code, exc.detail)



def _chat_auth(request: Request):
    user, redir = require_user(request)
    if redir:
        return None, JSONResponse({"error": {"message": "Sign in required", "type": "auth", "code": 401}}, status_code=401)
    return user, None
