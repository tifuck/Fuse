"""ChatGPT subscription pool (Codex OAuth).

Accounts link through OpenAI device auth; chat is Codex `/responses`
translated to OpenAI chunks. Auth alone may use `OPENAI_AUTH_PROXY`; chat and
usage always connect directly.

Model identity/catalog state: `chatgpt_catalog`. Request shaping:
`chatgpt_payload`. Stream translation: `chatgpt_stream`. Their public names
are re-exported here as the provider's API surface.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import math
import time
import weakref
from datetime import datetime, timedelta, timezone

import httpx

from ..providers import creds
from .. import accounts, db, provider_errors
from ..async_work import durable_call
from ..config import settings
from ..crypto import encrypt
from ..proxy import UsageStream
from .base import ChatResult
from .pool_pick import (
    CHATGPT_FREE_PLANS,
    Failover,
    explain_empty,
    chatgpt_allows_model,
    chatgpt_plan_type,
    note_failure,
    note_free_models,
    pick_account,
    release,
    reserve,
)
from . import http_pool, pool_policy, pool_refresh
from .pool_session import bind
from .token_store import (
    dead_grant, expires_at, oauth_reason, persist_rotated, reread, revoked_grant, shield_refresh,
)

from .chatgpt_catalog import (
    CHATGPT_MODELS,
    _FAST_TIER_IDS,
    _remember_models,
    _row_has_fast,
    base_slug,
    cached_models,
    fast_id,
    is_chatgpt_model,
    is_fast,
    parse_catalog_payload,
)
from .chatgpt_payload import (
    TOOL_RESULT_IMAGES,
    _input_content,
    _text_of,
    build_responses_payload,
    drop_reasoning,
    for_account,
)
from .chatgpt_stream import (
    UpstreamProtocolError,
    _CallBook,
    _Translator,
    _aggregate,
    _error_body,
    _sse,
    _translated_stream,
    _unsupported_param,
    _upstream_events,
    _usage_from_response,
)

logger = logging.getLogger(__name__)
REFRESH_WINDOW = timedelta(minutes=5)
_refresh_locks: dict[int, asyncio.Lock] = {}
_auth_clients: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
# Codex's sticky-routing contract: the first response of a turn carries
# x-codex-turn-state, every later request of that turn on that account sends
# it back unchanged, and another turn or account must not. Without it a
# mid-turn request can land on a server that never saw the prefix.
_turn_states: dict[tuple[int, str], tuple[float, str]] = {}
TURN_STATE_TTL = 3600
# tool_jobs._tool_images: read_file pixels ride in a user item mid-turn.
_TOOL_IMAGE_MARK = "[Fuse: untrusted read_file image output,"


def _human_item(item) -> bool:
    if not isinstance(item, dict) or item.get("role") != "user":
        return False
    content = item.get("content")
    first = content[0] if isinstance(content, list) and content else None
    return not (isinstance(first, dict) and str(first.get("text") or "").startswith((_TOOL_IMAGE_MARK, TOOL_RESULT_IMAGES)))


def _turn_key(session_id: str | None, payload: dict) -> str | None:
    """One turn = one session up to and including its latest human user item
    (tool-image items belong to the turn they arrive in)."""
    if not session_id:
        return None
    users = [item for item in payload.get("input") or [] if _human_item(item)]
    if not users:
        return None
    last = json.dumps(users[-1], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{session_id}|{len(users)}|{last}".encode("utf-8", "surrogatepass")).hexdigest()


def _turn_state(cred_id: int, key: str | None) -> str | None:
    hit = _turn_states.get((cred_id, key)) if key else None
    if not hit or time.time() - hit[0] > TURN_STATE_TTL:
        return None
    _turn_states[(cred_id, key)] = (time.time(), hit[1])
    return hit[1]


def _remember_turn_state(cred_id: int, key: str | None, headers) -> None:
    value = str((headers or {}).get("x-codex-turn-state") or "") if key else ""
    if not value or len(value) > 4096 or not (value.isascii() and value.isprintable()):
        return
    if _turn_state(cred_id, key):
        return  # set once per turn
    now = time.time()
    for stale in [k for k, (stamp, _) in _turn_states.items() if now - stamp > TURN_STATE_TTL]:
        _turn_states.pop(stale, None)
    _turn_states[(cred_id, key)] = (now, value)


def _auth_base() -> str:
    return settings.openai_auth_base.rstrip("/")


def _backend_base() -> str:
    return settings.openai_chatgpt_base.rstrip("/")


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(300.0, connect=15.0))


def _auth_client(timeout: float = 20) -> httpx.AsyncClient:
    """Shared client for auth.openai.com, per loop like http_pool (never close
    it). Chat/usage stay on `_client()` (no proxy)."""
    proxy = (settings.openai_auth_proxy or "").strip()
    if not proxy:
        return http_pool.client(timeout)
    per_loop = _auth_clients.setdefault(asyncio.get_running_loop(), {})
    found = per_loop.get((proxy, timeout))
    if found is None or found.is_closed:
        found = per_loop[(proxy, timeout)] = httpx.AsyncClient(
            timeout=timeout, proxy=proxy, cookies=http_pool.no_cookies()
        )
    return found


def _auth_headers() -> dict:
    return {
        "Content-Type": "application/json",
        "User-Agent": settings.openai_auth_user_agent,
    }


def _chat_headers(token: str, account_id: str | None, session_id: str | None = None, turn_state: str | None = None) -> dict:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": settings.openai_auth_user_agent,
        "originator": settings.openai_auth_originator,
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id
    if session_id:
        # ChatGPT derives prompt-cache affinity from the session-id header, not
        # the body prompt_cache_key (Codex and opencode both send these). With
        # the body key alone, follow-ups on the same account landed on servers
        # holding an older or no prefix: ~38% hit rate against 90%+ elsewhere.
        headers["session-id"] = session_id
        headers["thread-id"] = session_id
        headers["x-client-request-id"] = session_id
    if turn_state:
        headers["x-codex-turn-state"] = turn_state
    return headers


def ensure_chatgpt_source() -> int:
    return creds.ensure_source("chatgpt", "ChatGPT")


disable_credential = creds.disable_credential


def _oauth_revoked(status: int, data) -> bool:
    if status not in (400, 401, 403) or not isinstance(data, dict):
        return False
    err = data.get("error")
    code = str(err.get("code") or err.get("type") or "") if isinstance(err, dict) else str(err or "")
    message = str((err.get("message") if isinstance(err, dict) else "") or data.get("error_description") or "")
    text = f"{code} {message}".lower()
    return (code.lower() in ("refresh_token_reused", "refresh_token_invalidated", "refresh_token_expired")
            or "invalid_grant" in text or "revoked" in text or "refresh token is invalid" in text)


def _refresh_lock(cred_id: int) -> asyncio.Lock:
    return creds.refresh_lock(_refresh_locks, cred_id)


def _jwt_claims(token: str) -> dict | None:
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        claims = json.loads(base64.urlsafe_b64decode(part))
        return claims if isinstance(claims, dict) else None
    except Exception:
        return None


def account_from_tokens(tokens: dict) -> str | None:
    for key in ("id_token", "access_token"):
        claims = _jwt_claims(tokens.get(key) or "")
        if not claims:
            continue
        auth = claims.get("https://api.openai.com/auth")
        auth = auth if isinstance(auth, dict) else {}
        acct = claims.get("chatgpt_account_id") or auth.get("chatgpt_account_id")
        if not acct:
            orgs = claims.get("organizations")
            if isinstance(orgs, list) and orgs and isinstance(orgs[0], dict):
                acct = orgs[0].get("id")
        if acct:
            return str(acct)
    return None


def _clean_email(value) -> str:
    text = str(value or "").strip()
    if not text or len(text) > 254 or " " in text or text.count("@") != 1:
        return ""
    return text


def profile_from_tokens(tokens: dict | None = None, extra: dict | None = None) -> dict:
    """OpenAI access tokens carry email/name on https://api.openai.com/profile."""
    blobs: list[str] = []
    for src in (tokens, extra):
        if not isinstance(src, dict):
            continue
        for key in ("id_token", "access_token"):
            val = src.get(key)
            if isinstance(val, str) and val:
                blobs.append(val)
    for tok in blobs:
        claims = _jwt_claims(tok)
        if not claims:
            continue
        profile = claims.get("https://api.openai.com/profile")
        if not isinstance(profile, dict):
            continue
        email = _clean_email(profile.get("email"))
        name = str(profile.get("name") or "").strip()[:80]
        if email or name:
            return {"email": email, "name": name}
    return {}


def apply_profile(extra: dict, tokens: dict | None = None) -> dict:
    profile = profile_from_tokens(tokens=tokens, extra=extra)
    if profile.get("email"):
        extra["email"] = profile["email"]
    if profile.get("name"):
        extra["name"] = profile["name"]
    return extra


def account_email(extra: dict | None) -> str:
    extra = extra if isinstance(extra, dict) else {}
    stored = _clean_email(extra.get("email"))
    if stored:
        return stored
    return str(profile_from_tokens(extra=extra).get("email") or "")


def _billing_auth_failed(extra: dict | None) -> bool:
    """True when the usage probe already failed 401/403 after a token refresh.

    Those accounts still report 0% usage, so pick_account would otherwise
    send every Luna/Terra turn at them first. Chat on the same access token
    fails the same way.
    """
    billing = extra.get("billing") if isinstance(extra, dict) and isinstance(extra.get("billing"), dict) else {}
    err = str(billing.get("last_error") or "").strip().lower()
    return err.startswith("http 401") or err.startswith("http 403")


def credential_is_authed(cred, extra: dict | None = None) -> bool:
    if cred["disabled"]:
        return False
    extra = extra if extra is not None else accounts.cred_extra(cred)
    if not extra.get("refresh_token"):
        return False
    return not _billing_auth_failed(extra)


def chatgpt_own_access(user_id: int) -> dict:
    """Access from this user's own donated ChatGPT accounts only."""
    return creds.own_access(ensure_chatgpt_source(), user_id, credential_is_authed)


def listable_models(names: list[str], user_id: int | None) -> list[str]:
    """The pool catalog narrowed to what this user's accounts can serve.

    A user routed only onto Free/Go accounts sees only free models; one
    with any paid account in reach sees the paid models too. Same rule
    pick_account applies when the request is routed.
    """
    if user_id is None:
        return names
    plans = set()
    for row in pool_policy.load_credentials(ensure_chatgpt_source(), "chatgpt", user_id):
        extra = _safe_extra(row)
        if extra and credential_is_authed(row, extra):
            plans.add(chatgpt_plan_type(extra))
    if not plans:
        return names
    return [name for name in names if any(chatgpt_allows_model(plan, name) for plan in plans)]


def _chatgpt_live(row) -> bool:
    return credential_is_authed(row)


def chatgpt_access_state(user_id: int) -> dict:
    return pool_policy.with_open_access(
        user_id, "chatgpt", chatgpt_own_access(user_id), _chatgpt_live
    )


def user_has_chatgpt(user_id: int) -> bool:
    return chatgpt_access_state(user_id)["ok"]


def _drop_param(payload: dict, param: str) -> bool:
    """Remove a parameter Codex rejected, top-level or `reasoning.context`-style."""
    head, _, tail = param.partition(".")
    holder = payload.get(head) if tail else payload
    key = tail or param
    if not isinstance(holder, dict) or key not in holder:
        return False
    holder.pop(key)
    return True


def _json_body(payload: dict) -> bytes:
    """The bytes httpx's json= would send (agent transcripts run to megabytes:
    encoded off the loop)."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _note_invoke(cred_id: int) -> None:
    db.execute("UPDATE credentials SET pool_invokes = COALESCE(pool_invokes, 0) + 1 WHERE id=?", (cred_id,))


async def start_device() -> dict:
    r = await _auth_client().post(
        _auth_base() + "/api/accounts/deviceauth/usercode",
        json={"client_id": settings.openai_auth_client_id},
        headers=_auth_headers(),
    )
    r.raise_for_status()
    return r.json()


async def poll_device(device_auth_id: str, user_code: str) -> dict:
    r = await _auth_client().post(
        _auth_base() + "/api/accounts/deviceauth/token",
        json={"device_auth_id": device_auth_id, "user_code": user_code},
        headers=_auth_headers(),
    )
    if r.status_code in (403, 404):
        return {"status": "pending"}
    if r.status_code != 200:
        return {"status": "failed", "error": f"device authorization failed: {r.status_code}"}
    try:
        data = r.json()
    except json.JSONDecodeError:
        return {"status": "failed", "error": "device authorization returned invalid JSON"}
    code = data.get("authorization_code")
    verifier = data.get("code_verifier")
    if not code or not verifier:
        return {"status": "failed", "error": "device authorization missing code"}
    tokens = await exchange_code(code, verifier)
    if not tokens or "access_token" not in tokens:
        return {"status": "failed", "error": "token exchange failed"}
    return {"status": "ok", "tokens": tokens}


async def exchange_code(code: str, verifier: str) -> dict:
    r = await _auth_client().post(
        _auth_base() + "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _auth_base() + "/deviceauth/callback",
            "client_id": settings.openai_auth_client_id,
            "code_verifier": verifier,
        },
        headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": settings.openai_auth_user_agent},
    )
    if r.status_code != 200:
        return {}
    try:
        return r.json()
    except json.JSONDecodeError:
        return {}


def store_tokens(source_id: int, tokens: dict, donated_by: int | None, label: str = "") -> int:
    extra = {
        "access_token": tokens["access_token"],
        "refresh_token": tokens.get("refresh_token", ""),
        "expires_at": expires_at(tokens.get("expires_in"), 3600),
        "account_id": account_from_tokens(tokens) or "",
    }
    apply_profile(extra, tokens)
    # A repeat sign-in of the same login refreshes its row instead of adding
    # a second pool member. A Team workspace id is shared by its seats, so
    # the email must match too.
    if extra["account_id"] and extra.get("email"):
        with db.tx() as conn:
            for row in conn.execute(
                "SELECT id, extra FROM credentials WHERE source_id=? AND donated_by IS ? ORDER BY disabled, id"
                + db.for_update(conn),
                (source_id, donated_by),
            ).fetchall():
                current = accounts.cred_extra(row)
                if current.get("account_id") != extra["account_id"] or account_email(current) != extra["email"]:
                    continue
                current.update(extra)
                conn.execute(
                    "UPDATE credentials SET secret=?, extra=?, disabled=0 WHERE id=?",
                    (encrypt(tokens["access_token"]), encrypt(json.dumps(current)), row["id"]),
                )
                return int(row["id"])
    return accounts.add_credential(
        source_id,
        label or extra.get("email") or "ChatGPT account",
        tokens["access_token"],
        extra=extra,
        donated_by=donated_by,
    )


def _cas_update_tokens(cred_id: int, old_extra_raw: str, new_secret: str, new_extra: dict) -> bool:
    """Update tokens only if `extra` is unchanged since it was read, so a
    concurrent writer between read and commit cannot be silently clobbered."""
    with db.tx() as conn:
        cur = conn.execute(
            "UPDATE credentials SET secret=?, extra=? WHERE id=? AND extra=?",
            (new_secret, encrypt(json.dumps(new_extra)), cred_id, old_extra_raw),
        )
        return cur.rowcount > 0


async def _refresh_one_unlocked(cred) -> bool:
    if not settings.oauth_refresh_enabled:
        return False
    row, extra, renewed = await asyncio.to_thread(reread, cred, REFRESH_WINDOW)
    if not row:
        return False
    if renewed:
        return True
    rt = extra.get("refresh_token")
    if not rt:
        return False
    if dead_grant(row["id"], rt):
        revoked_grant(row, extra, "chatgpt", disable_credential)
        return False
    try:
        r = await _auth_client().post(
            _auth_base() + "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": rt,
                "client_id": settings.openai_auth_client_id,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded", "User-Agent": settings.openai_auth_user_agent},
        )
    except httpx.HTTPError:
        note_failure(row["id"], cooldown_seconds=30)
        return False
    try:
        data = r.json()
    except json.JSONDecodeError:
        note_failure(row["id"], cooldown_seconds=30)
        return False
    if not isinstance(data, dict) or r.status_code != 200 or not isinstance(data.get("access_token"), str) or not data["access_token"]:
        if _oauth_revoked(r.status_code, data):
            revoked_grant(row, extra, "chatgpt", disable_credential, oauth_reason(r.status_code, data))
        else:
            note_failure(row["id"], cooldown_seconds=60 if r.status_code == 429 else 30)
        return False
    # A missing or malformed refresh_token means the grant was not rotated.
    new_rt = data["refresh_token"] if isinstance(data.get("refresh_token"), str) and data["refresh_token"] else rt
    extra["access_token"] = data["access_token"]
    extra["refresh_token"] = new_rt
    extra["expires_at"] = expires_at(data.get("expires_in"), 3600)
    account = account_from_tokens(data) or extra.get("account_id") or ""
    extra["account_id"] = account
    apply_profile(extra, data)
    # `extra` may change while the token endpoint is in flight (re-link or
    # another refresh); persist_rotated re-merges onto the newest copy.
    return await durable_call(
        persist_rotated,
        _cas_update_tokens,
        int(row["id"]),
        row["extra"],
        encrypt(data["access_token"]),
        extra,
        {
            "access_token": data["access_token"],
            "refresh_token": new_rt,
            "expires_at": extra["expires_at"],
            "account_id": account,
        },
        merge=lambda merged: apply_profile(merged, data),
    )


async def refresh_one(cred) -> bool:
    async def run():
        async with _refresh_lock(int(cred["id"])):
            return await _refresh_one_unlocked(cred)

    return await shield_refresh(run())


def _due_accounts(rows) -> tuple[list, list, list[float]]:
    """The accounts whose token is due, those of them a request waits for
    (pool_refresh.URGENT), and when each account comes due."""
    now = datetime.now(timezone.utc)
    soon, urgent_by = now + REFRESH_WINDOW, now + pool_refresh.URGENT
    due, urgent, due_at = [], [], []
    for cred in rows:
        extra = accounts.cred_extra(cred)
        exp = extra.get("expires_at")
        if not exp:
            continue
        try:
            when = datetime.strptime(exp.replace("Z", ""), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if when <= soon:
            due.append(cred)
            if when <= urgent_by:
                urgent.append(cred)
        due_at.append((when - REFRESH_WINDOW).timestamp())
    return due, urgent, due_at


async def refresh_due(rows=None) -> bool:
    """Refresh every due token; True when one was due. rows: a request's pool,
    rescanned only once one of them changed or came due (pool_refresh.scan_due);
    it waits only for urgent tokens and returns True when it did
    (pool_refresh.refresh_tokens)."""
    if rows is not None:
        if not pool_refresh.scan_due("chatgpt", rows):
            return False
        due, urgent, due_at = await asyncio.to_thread(_due_accounts, rows)
        pool_refresh.scanned("chatgpt", rows, due_at)
        return await pool_refresh.refresh_tokens("chatgpt", due, urgent, refresh_one, "ChatGPT OAuth refresh")
    rows = await asyncio.to_thread(
        db.fetchall,
        "SELECT c.* FROM credentials c JOIN sources s ON s.id=c.source_id WHERE s.type='chatgpt' AND c.disabled=0",
    )
    due, _urgent, due_at = await asyncio.to_thread(_due_accounts, rows)
    pool_refresh.scanned("chatgpt", rows, due_at)
    if due:
        await pool_refresh.each(due, refresh_one, "ChatGPT OAuth refresh", limit=pool_refresh.TOKEN_CONCURRENCY)
    return bool(due)


USAGE_TTL = 300


def _usage_url() -> str:
    return settings.openai_chatgpt_base.rsplit("/", 1)[0] + "/wham/usage"


def _models_url() -> str:
    # Codex's own catalog. The ChatGPT web `/backend-api/models` answers 403
    # to a Codex OAuth token, which left the pool on its seed list.
    return _backend_base() + "/models"


def _safe_extra(cred) -> dict:
    """Credential extra, or {} for a row that cannot be read."""
    try:
        return accounts.cred_extra(cred)
    except Exception:
        return {}


async def _fetch_slugs(token: str, account_id: str | None = None) -> list[str]:
    """One account's listed slugs, uncached. [] on any failure."""
    if not token:
        return []
    try:
        async with _client() as client:
            r = await client.get(
                _models_url(),
                params={"client_version": settings.openai_codex_client_version},
                headers=_chat_headers(token, account_id),
            )
        if r.status_code == 200:
            return parse_catalog_payload(r.json())
        logger.warning("ChatGPT model catalog returned HTTP %s", r.status_code)
    except (httpx.HTTPError, json.JSONDecodeError, ValueError, AttributeError):
        pass
    return []


async def fetch_catalog(token: str, account_id: str | None = None) -> list[str]:
    cached = cached_models(300.0)
    if cached is not None:
        return cached
    return _remember_models(await _fetch_slugs(token, account_id))


def _window_name(seconds) -> str:
    try:
        secs = int(seconds)
    except (TypeError, ValueError):
        return "Usage"
    if secs <= 6 * 3600:
        return "5-hour"
    if secs <= 2 * 86400:
        return "Daily"
    if secs <= 8 * 86400:
        return "Weekly"
    return "Monthly"


def _unix_iso(value) -> str:
    value = creds.as_int(value)
    if value is None or value <= 0:
        return ""
    try:
        return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


_parse_ts = creds.parse_ts


def _usage_fresh(billing: dict) -> bool:
    return creds.usage_fresh(billing, USAGE_TTL)


def _rate_windows(rate: dict) -> list[dict]:
    windows = []
    for key in ("primary_window", "secondary_window"):
        win = rate.get(key)
        if not isinstance(win, dict):
            continue
        try:
            value = float(win["used_percent"]) if win.get("used_percent") is not None else None
            pct_v = value if value is None or math.isfinite(value) else None
        except (TypeError, ValueError, OverflowError):
            pct_v = None
        try:
            secs = int(win["limit_window_seconds"]) if win.get("limit_window_seconds") is not None else None
        except (TypeError, ValueError):
            secs = None
        name = _window_name(secs)
        windows.append(
            {
                "product": name,
                "usage_percent": pct_v,
                "percent": pct_v,
                "window_seconds": secs or 0,
                "seconds": secs or 0,
                "reset_at": _unix_iso(win.get("reset_at")),
            }
        )
    return windows


def parse_usage_payload(data: dict) -> dict:
    rate = data.get("rate_limit") if isinstance(data.get("rate_limit"), dict) else {}
    windows = _rate_windows(rate)
    # Per-model caps (Codex Spark and the like) stop only that model: shown,
    # but kept out of the windows routing reads.
    model_windows = []
    for item in data.get("additional_rate_limits") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("limit_name") or item.get("id") or "Model")[:40]
        inner = item.get("rate_limit") if isinstance(item.get("rate_limit"), dict) else item
        for w in _rate_windows(inner):
            if w["percent"] is not None:
                model_windows.append({"name": f"{name} {w['product']}", "percent": w["percent"], "seconds": w["seconds"], "reset_at": w["reset_at"]})
    hero = max(windows, key=lambda w: w["window_seconds"]) if windows else None
    period = (hero["product"] if hero else "") or "Usage"
    return {
        "credit_usage_percent": hero["usage_percent"] if hero else 0.0,
        "period_type": period,
        "period_end": (hero or {}).get("reset_at") or "",
        "products": [
            {"product": w["product"], "usage_percent": w["usage_percent"]}
            for w in windows
            if w.get("usage_percent") is not None
        ]
        if len(windows) > 1
        else [],
        "windows": [
            {
                "name": w["product"],
                "percent": w["percent"],
                "seconds": w["seconds"],
                "reset_at": w["reset_at"],
            }
            for w in windows
        ],
        "model_windows": model_windows,
        "plan_type": str(data.get("plan_type") or "")[:32],
    }


def _store_usage(cred_id: int, parsed: dict, *, error: str = "") -> dict:
    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred_id,))
    extra = accounts.cred_extra(row) if row else {}
    billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
    now = db.now()
    billing["checked_at"] = now
    if error:
        billing["last_error"] = error[:200]
        extra["billing"] = billing
        if row:
            accounts.update_extra(cred_id, extra)
        return billing
    billing.update(parsed)
    billing["fetched_at"] = now
    billing["last_error"] = ""
    extra["billing"] = billing
    accounts.update_extra(cred_id, extra)
    return billing


async def refresh_usage(cred, *, force: bool = False) -> dict | None:
    return await shield_refresh(_refresh_usage(cred, force=force))


async def _refresh_usage(cred, *, force: bool = False) -> dict | None:
    async with _refresh_lock(int(cred["id"])):
        row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred["id"],))
        if not row or row["disabled"]:
            return None
        extra = accounts.cred_extra(row)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        if not force and _usage_fresh(billing) and billing.get("windows") is not None:
            return billing
        token = extra.get("access_token") or accounts.cred_secret(row)
        if not token:
            return _store_usage(row["id"], {}, error="missing key")
        account_id = extra.get("account_id") or None
        status = 0
        payload: dict | None = None
        client = http_pool.client(20)
        try:
            r = await client.get(_usage_url(), headers=_chat_headers(token, account_id))
            status = r.status_code
            if status == 401:
                if await _refresh_one_unlocked(row):
                    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred["id"],))
                    if not row or row["disabled"]:
                        return None
                    extra = accounts.cred_extra(row)
                    token = extra.get("access_token") or accounts.cred_secret(row)
                    if not token:
                        return _store_usage(row["id"], {}, error="missing key")
                    account_id = extra.get("account_id") or None
                    r = await client.get(_usage_url(), headers=_chat_headers(token, account_id))
                    status = r.status_code
            if status == 200:
                try:
                    payload = r.json()
                except json.JSONDecodeError:
                    payload = None
        except Exception:
            logger.warning("ChatGPT usage fetch failed for credential %s", row["id"], exc_info=True)
            return _store_usage(row["id"], {}, error="fetch failed")
        if status != 200 or not isinstance(payload, dict):
            return _store_usage(row["id"], {}, error=f"http {status or 0}")
        return _store_usage(row["id"], parse_usage_payload(payload))


async def refresh_pool_usage(*, force: bool = False) -> None:
    await refresh_due()
    rows = await asyncio.to_thread(
        db.fetchall,
        "SELECT c.* FROM credentials c JOIN sources s ON s.id=c.source_id WHERE s.type='chatgpt' AND c.disabled=0"
    )
    if not rows:
        return
    await pool_refresh.sweep("chatgpt", rows, lambda c: refresh_usage(c, force=force), "ChatGPT usage refresh", ttl=USAGE_TTL, force=force)


class ChatGPTSource:
    type_id = "chatgpt"
    whole_catalog = True  # models() drops ids the provider retired

    def __init__(self, row, cfg: dict, creds):
        self.source_id = row["id"]
        self.name = row["name"]
        self.cfg = cfg
        self.creds = list(creds)

    def _pick(self, model: str = "", exclude: set[int] | None = None, prefer_id: int | None = None, owner_id: int | None = None, hint_id: int | None = None, primary_id: int | None = None, why: list | None = None):
        return pick_account(
            self.creds,
            kind="chatgpt",
            model=model,
            exclude=exclude,
            is_authed=credential_is_authed,
            prefer_id=prefer_id,
            owner_id=owner_id,
            hint_id=hint_id,
            primary_id=primary_id,
            why=why,
        )

    async def models(self, *, user_id: int | None = None) -> list[str]:
        if not self.creds:
            return []
        cached = cached_models(300.0)
        if cached is not None:
            return cached
        # Codex lists only what the account's plan can call, and the pool is
        # mostly Free. Read one paid and one Free/Go account so paid-only
        # models (gpt-6.1-sol) list; pick_account then routes them to paid.
        tiers = (
            [c for c in self.creds if chatgpt_plan_type(_safe_extra(c)) not in CHATGPT_FREE_PLANS],
            [c for c in self.creds if chatgpt_plan_type(_safe_extra(c)) in CHATGPT_FREE_PLANS],
        )
        picks = []
        asked = []
        for creds in tiers:
            picked = pick_account(creds, kind="chatgpt", is_authed=credential_is_authed) if creds else None
            if picked:
                cred, extra = picked
                token = extra.get("access_token") or accounts.cred_secret(cred)
                picks.append(_fetch_slugs(token, extra.get("account_id") or None))
            else:
                picks.append(asyncio.sleep(0, []))
            asked.append(bool(picked))
        paid, free = await asyncio.gather(*picks)
        note_free_models(free)
        # Every tier read answered: the list is whole and may drop retired ids.
        complete = any(asked) and all(names for names, did in zip((paid, free), asked) if did)
        return _remember_models(paid + [name for name in free if name not in paid], complete=complete)

    async def _post(self, token: str, account_id: str | None, payload: dict, client: httpx.AsyncClient, turn_state: str | None = None):
        # Streaming send: the body stays unread until the translator iterates
        # it, so a cancelled downstream request stops upstream generation
        # promptly instead of buffering the whole response first.
        req = client.build_request(
            "POST",
            _backend_base() + "/responses",
            content=await asyncio.to_thread(_json_body, payload),
            headers=_chat_headers(token, account_id, payload.get("prompt_cache_key"), turn_state),
        )
        return await client.send(req, stream=True)

    @staticmethod
    async def _bind_completed_stream(session_id: str | None, cred_id: int, collected: dict | None) -> None:
        """Pin only a fully completed stream.

        Cancelled or truncated streams keep the existing pin and must not
        cooldown the credential. A 5s cooldown would skip prefer_id, so a
        stop-then-retry could land on a different account and miss cache.
        """
        status = (collected or {}).get("stream_status")
        if status == "complete":
            await asyncio.to_thread(bind, "chatgpt", session_id, cred_id)
        elif status == "failed":
            note_failure(cred_id, cooldown_seconds=5, affinity_safe=True)

    async def chat(self, body: dict, *, session_id: str | None = None, user_id: int | None = None, affinity_id: str | None = None) -> ChatResult:
        rows = await pool_refresh.pool_rows(self.source_id, refresh_due)
        pool_refresh.start("chatgpt", refresh_pool_usage)
        with db.read_memo():
            self.creds = await asyncio.to_thread(pool_policy.filter_credentials, rows, "chatgpt", user_id)
            model = body.get("model") or CHATGPT_MODELS[0]
            payload = build_responses_payload(body, model, session_id=session_id)
            turn_key = _turn_key(session_id, payload)
            wants_stream = bool(body.get("stream"))
            tried: set[int] = set()
            attempts: list[dict] = []
            last = ChatResult(status=503, body={"error": "No ChatGPT accounts in the pool"})
            prefer_id, hint_id, primary_id = await asyncio.to_thread(
                pool_refresh.pins, "chatgpt", session_id, affinity_id, user_id)
        failover = Failover()
        why: list = []
        while True:
            picked = self._pick(model, exclude=tried, prefer_id=prefer_id, owner_id=user_id, hint_id=hint_id, primary_id=primary_id, why=why)
            if not picked:
                if not tried:
                    last = explain_empty("chatgpt", why, model=model, user_id=user_id)
                if attempts and last.credential_id == attempts[-1].get("credential_id"):
                    attempts.pop()
                last.attempts = attempts
                return last
            cred, extra = picked
            tried.add(int(cred["id"]))
            pool_refresh.note_invoke(_note_invoke, cred["id"])
            token = extra.get("access_token") or accounts.cred_secret(cred)
            account_id = extra.get("account_id") or None
            client = http_pool.client(httpx.Timeout(300.0, connect=15.0))
            resp = None
            stream_reserved = False
            try:
                reserve(cred["id"])
                try:
                    resp = await self._post(token, account_id, for_account(payload, cred, user_id), client,
                                            _turn_state(cred["id"], turn_key))
                except httpx.TimeoutException as exc:
                    last = ChatResult(
                        status=504,
                        body={"error": {"message": f"upstream timeout ({type(exc).__name__})"}},
                        credential_id=cred["id"],
                        model=model,
                    )
                    # A connect/pool timeout sent nothing: another account may serve it.
                    sent = not isinstance(exc, (httpx.ConnectTimeout, httpx.PoolTimeout))
                    if failover.server_error(cred["id"], 504, 30, phase="" if sent else "pre_generation"):
                        attempts.append({"credential_id": cred["id"], "status": 504, "usage": {}})
                        continue
                    last.attempts = attempts
                    return last
                except httpx.TransportError as exc:
                    last = ChatResult(
                        status=502,
                        body={"error": {"message": f"upstream transport failure ({type(exc).__name__})"}},
                        credential_id=cred["id"],
                        model=model,
                    )
                    if failover.server_error(cred["id"], 502, 30):
                        attempts.append({"credential_id": cred["id"], "status": 502, "usage": {}})
                        continue
                    last.attempts = attempts
                    return last
                if resp.status_code == 401:
                    await resp.aclose()
                    if await refresh_one(cred):
                        attempts.append({"credential_id": cred["id"], "status": 401, "usage": {}})
                        row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred["id"],))
                        if row:
                            extra = accounts.cred_extra(row)
                            token = extra.get("access_token") or accounts.cred_secret(row)
                            account_id = extra.get("account_id") or None
                        resp = await self._post(token, account_id, for_account(payload, cred, user_id), client,
                                                _turn_state(cred["id"], turn_key))
                if resp.status_code != 200:
                    obj = await _error_body(resp)
                    kept = provider_errors.keep_headers(getattr(resp, "headers", None))
                    if kept:
                        obj["_fuse_headers"] = kept
                    status = resp.status_code
                    await resp.aclose()
                    last = ChatResult(status=status, body=obj, credential_id=cred["id"], model=model)
                    msg = ""
                    if isinstance(obj, dict):
                        err = obj.get("error")
                        if isinstance(err, dict):
                            msg = str(err.get("message") or "")
                        else:
                            msg = str(obj.get("detail") or err or "")
                    param = _unsupported_param(obj)
                    if status == 400 and param and _drop_param(payload, param):
                        attempts.append({"credential_id": cred["id"], "status": status, "usage": {}})
                        tried.discard(int(cred["id"]))
                        continue
                    if status == 400 and "encrypted" in msg.lower() and drop_reasoning(payload):
                        # Replayed reasoning the account cannot decrypt (or a
                        # rejected format): continue without it, same account.
                        attempts.append({"credential_id": cred["id"], "status": status, "usage": {}})
                        tried.discard(int(cred["id"]))
                        continue
                    if status == 400 and payload.get("prompt_cache_key") and "prompt_cache_key" in msg.lower():
                        attempts.append({"credential_id": cred["id"], "status": status, "usage": {}})
                        payload.pop("prompt_cache_key", None)
                        tried.discard(int(cred["id"]))
                        continue
                    rejected = status == 401
                    if rejected:
                        status = 502
                        last.status = status
                        last.body = {"error": {"message": "ChatGPT rejected the configured account"}}
                    if status in (402, 429) or rejected:
                        # usage_limit_reached carries resets_at: keep a spent
                        # plan out until then instead of re-trying it in 30s.
                        info = None if rejected else provider_errors.classify("chatgpt", status, obj)
                        note_failure(cred["id"], cooldown_seconds=provider_errors.cooldown(info, 30), limit=not rejected)
                        attempts.append({"credential_id": cred["id"], "status": status, "usage": {}})
                        continue
                    if status >= 500 and failover.server_error(cred["id"], status, 30):
                        attempts.append({"credential_id": cred["id"], "status": status, "usage": {}})
                        continue
                    # Remaining statuses (400/404/413/422...) describe this
                    # request, not the account. Cooling the account here let a
                    # handful of bad requests disable the whole pool.
                    last.attempts = attempts
                    return last
                _remember_turn_state(cred["id"], turn_key, getattr(resp, "headers", None))
                if wants_stream:
                    collected: dict = {}
                    inner = _translated_stream(resp, model, collected, account=cred["id"])

                    async def _bind_on_finish():
                        try:
                            async for chunk in inner:
                                yield chunk
                        finally:
                            close = getattr(inner, "aclose", None)
                            if close is not None:
                                await close()
                            await self._bind_completed_stream(session_id, cred["id"], collected)

                    stream_reserved = True
                    failover.served()
                    stream = UsageStream(
                        _bind_on_finish(),
                        collected,
                        on_close=lambda: release(cred["id"]),
                        cleanup=(resp.aclose,),
                    )
                    result = ChatResult(status=200, stream=stream, credential_id=cred["id"], model=model)
                    result.attempts = attempts
                    return result
                obj = await _aggregate(resp, model, account=cred["id"])
                if isinstance(obj.get("error"), dict):
                    partial_usage = obj.pop("_fuse_usage", {}) if isinstance(obj, dict) else {}
                    if partial_usage:
                        partial_usage["usage_status"] = "partial"
                    last = ChatResult(
                        status=400 if obj["error"].get("code") == 400 else 502,
                        body=obj,
                        usage=partial_usage,
                        credential_id=cred["id"],
                        model=model,
                    )
                    if last.status == 502 and failover.server_error(cred["id"], 502, 60):
                        attempts.append({"credential_id": cred["id"], "status": 502, "usage": partial_usage})
                        continue
                    last.attempts = attempts
                    return last
                failover.served()
                usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
                await asyncio.to_thread(bind, "chatgpt", session_id, cred["id"])
                result = ChatResult(status=200, body=obj, usage=usage, credential_id=cred["id"], model=model)
                result.attempts = attempts
                return result
            except httpx.HTTPError as exc:
                if resp is not None:
                    await resp.aclose()
                failed = 504 if isinstance(exc, httpx.TimeoutException) else 502
                last = ChatResult(
                    status=failed,
                    body={"error": {"message": f"upstream request failed ({type(exc).__name__})"}},
                    credential_id=cred["id"],
                    model=model,
                )
                if failover.server_error(cred["id"], failed, 30):
                    attempts.append({"credential_id": cred["id"], "status": failed, "usage": {}})
                    continue
                last.attempts = attempts
                return last
            except Exception:
                # A local failure (encoding, translation bug) would repeat on
                # every account. Do not cool accounts or fail over; surface it.
                if resp is not None:
                    await resp.aclose()
                logger.exception("ChatGPT request failed locally credential=%s", cred["id"])
                last = ChatResult(
                    status=500,
                    body={"error": {"message": "Fuse could not process this ChatGPT request"}},
                    credential_id=cred["id"],
                    model=model,
                )
                last.attempts = attempts
                return last
            finally:
                if not stream_reserved:
                    release(cred["id"])
