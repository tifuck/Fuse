"""Claude subscription pool.

Browser PKCE matches Claude Code (`claude /login`). A hosted dashboard cannot
receive Anthropic's localhost redirect, so the user pastes the `code#state`
value Claude shows, the same remote finish as Devin. Chat is the Messages API
translated to OpenAI chunks. Probes are profile only — never a completion.

Model identity/catalog state: `claude_catalog`. Request shaping:
`claude_payload`. Stream translation: `claude_stream`. Message threads (send
only the new turn): `claude_thread`. Their public names are re-exported here
as the provider's API surface.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import time
from datetime import datetime, timedelta, timezone
from functools import partial
from urllib.parse import urlencode

import httpx

from ..providers import creds, logins
from .. import accounts, db, provider_errors
from ..async_work import durable_call
from ..config import settings
from ..plan_usage.cycles import restarted
from ..crypto import encrypt
from ..proxy import UsageStream, transport_phase
from .base import ChatResult, UnsupportedInput
from .grok import apply_usage_guard, is_held as credential_is_held
from .pool_pick import Failover, auth_failure_confirmed, explain_empty, note_failure, pick_account, release, reserve
from . import claude_thread, http_pool, pool_policy, pool_refresh
from .pool_session import bind
from .token_store import (
    dead_grant, oauth_reason, persist_rotated, reread, revoked_grant, shield_refresh,
)

from .claude_catalog import (
    CLAUDE_MODELS,
    CLAUDE_MODEL_META,
    _meta_for,
    _remember_models,
    cached_models,
    default_effort,
    efforts_for,
    fuse_id,
    is_claude_model,
    model_label,
    model_window,
    parse_catalog_payload,
    upstream_id,
)
from .claude_payload import (
    _ANTHROPIC_VERSION,
    _BETA,
    _THINKING_OFF,
    _chat_headers,
    _image_block,
    _mark_cache_breakpoint,
    _requested_effort,
    _text_of,
    _thinking_blocks,
    _tool_choice,
    _tool_use_block,
    _user_blocks,
    build_messages_payload,
)
from .claude_stream import (
    UpstreamProtocolError,
    _aggregate,
    _error_fields,
    _error_message,
    _signature_retryable,
    _sse,
    _translated_stream,
    _upstream_events,
    _Translator,
)

USAGE_TTL = 300
# The profile (plan, email) changes rarely: a usage read refreshes it at most this often,
# and at once when use falls or starts over before its reset (an upgrade's new limit).
PROFILE_TTL = 3600
REFRESH_WINDOW = timedelta(minutes=5)
_refresh_locks: dict[int, asyncio.Lock] = {}

SCOPES = (
    "org:create_api_key",
    "user:profile",
    "user:inference",
    "user:sessions:claude_code",
    "user:mcp_servers",
    "user:file_upload",
    "user:plugins",
)


def _refresh_lock(cred_id: int) -> asyncio.Lock:
    return creds.refresh_lock(_refresh_locks, cred_id)


disable_credential = creds.disable_credential


def ensure_claude_source() -> int:
    return creds.ensure_source("claude", "Claude")


def _row_get(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def _parse_ts(ts: str) -> datetime | None:
    return creds.parse_ts(ts, strip_offset=False)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def authorize_url(*, challenge: str, state: str, console: bool = False) -> str:
    base = settings.claude_console_authorize_url if console else settings.claude_authorize_url
    query = urlencode(
        {
            "code": "true",
            "client_id": settings.claude_client_id,
            "response_type": "code",
            "redirect_uri": settings.claude_manual_redirect_url,
            "scope": " ".join(SCOPES),
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
    )
    return f"{base}?{query}"


def start_login(*, console: bool = False) -> dict:
    verifier, challenge = _pkce_pair()
    state = _b64url(secrets.token_bytes(32))
    return {
        "verifier": verifier,
        "state": state,
        "auth_url": authorize_url(challenge=challenge, state=state, console=console),
        "console": bool(console),
    }


def parse_manual_code(raw: str) -> tuple[str, str]:
    text = (raw or "").strip()
    if "#" not in text:
        return "", ""
    code, state = text.rsplit("#", 1)
    return code.strip(), state.strip()


def _oauth_revoked(status: int, data) -> bool:
    if status not in (400, 401, 403) or not isinstance(data, dict):
        return False
    err = data.get("error")
    code = str(err.get("code") or err.get("type") or "") if isinstance(err, dict) else str(err or "")
    message = str((err.get("message") if isinstance(err, dict) else "") or data.get("error_description") or "")
    text = f"{code} {message}".lower()
    return "invalid_grant" in text or "revoked" in text


def _cas_update_tokens(cred_id: int, old_extra_raw: str, new_secret: str, new_extra: dict) -> bool:
    with db.tx() as conn:
        cur = conn.execute(
            "UPDATE credentials SET secret=?, extra=? WHERE id=? AND extra=?",
            (new_secret, encrypt(json.dumps(new_extra)), cred_id, old_extra_raw),
        )
        return cur.rowcount > 0


def _expires_at(seconds) -> str:
    try:
        span = int(seconds or 28800)
    except (TypeError, ValueError, OverflowError):
        span = 28800
    span = max(60, min(span, 31536000))
    return (datetime.now(timezone.utc) + timedelta(seconds=span)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _account_from_token(data: dict) -> dict:
    account = data.get("account") if isinstance(data.get("account"), dict) else {}
    org = data.get("organization") if isinstance(data.get("organization"), dict) else {}
    return {
        "account_id": str(account.get("uuid") or "")[:128],
        "email": str(account.get("email_address") or account.get("email") or "")[:254],
        "organization_uuid": str(org.get("uuid") or "")[:128],
    }


def store_tokens(source_id: int, tokens: dict, donated_by: int | None, label: str = "", *, profile: dict | None = None) -> int:
    ident = _account_from_token(tokens)
    extra = {
        "auth_kind": "oauth",
        "access_token": tokens["access_token"],
        "refresh_token": tokens.get("refresh_token") or "",
        "expires_at": _expires_at(tokens.get("expires_in")),
        "scope": tokens.get("scope") or " ".join(SCOPES),
        "account_id": ident["account_id"],
        "email": ident["email"],
        "organization_uuid": ident["organization_uuid"],
    }
    if isinstance(profile, dict) and profile:
        extra["profile"] = profile
        sub = str(profile.get("subscription_type") or "")
        if sub:
            extra["subscription_type"] = sub
        if not extra["email"]:
            extra["email"] = str(profile.get("email") or "")[:254]
        if not extra["account_id"]:
            extra["account_id"] = str(profile.get("account_id") or "")[:128]
    account_id = extra.get("account_id") or ""
    if account_id:
        with db.tx() as conn:
            for row in conn.execute(
                "SELECT id, label, extra FROM credentials WHERE source_id=? AND donated_by IS ? ORDER BY disabled, id"
                + db.for_update(conn),
                (source_id, donated_by),
            ).fetchall():
                current = accounts.cred_extra(row)
                if str(current.get("account_id") or "") != account_id:
                    continue
                current.update(extra)
                conn.execute(
                    "UPDATE credentials SET secret=?, extra=?, disabled=0, label=? WHERE id=?",
                    (encrypt(tokens["access_token"]), encrypt(json.dumps(current)),
                     label or row["label"] or extra["email"] or "Claude account", row["id"]),
                )
                return int(row["id"])
    return accounts.add_credential(
        source_id,
        label or extra["email"] or "Claude account",
        tokens["access_token"],
        extra=extra,
        donated_by=donated_by,
    )


def _bearer(cred, extra: dict) -> str:
    return str(extra.get("access_token") or accounts.cred_secret(cred) or "")


def credential_is_authed(cred, extra: dict | None = None) -> bool:
    if _row_get(cred, "disabled"):
        return False
    extra = extra if extra is not None else accounts.cred_extra(cred)
    token = extra.get("access_token") or accounts.cred_secret(cred)
    if not token:
        return False
    if extra.get("refresh_token"):
        return True
    billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
    err = str(billing.get("last_error") or "").lower()
    if "401" in err or "403" in err:
        return False
    return True


def is_held(cred, now: datetime | None = None) -> bool:
    return credential_is_held(cred, now)


def billing_has_subscription(billing: dict | None) -> bool:
    billing = billing if isinstance(billing, dict) else {}
    if billing.get("subscription_type"):
        return True
    if billing.get("organization_type"):
        return True
    return bool(billing.get("fetched_at")) and not billing.get("last_error")


def account_email(extra: dict | None) -> str:
    extra = extra if isinstance(extra, dict) else {}
    text = str(extra.get("email") or "").strip()
    if text and len(text) <= 254 and " " not in text and text.count("@") == 1:
        return text
    return ""


def _window_percent(raw) -> float | None:
    if not isinstance(raw, dict):
        return None
    # utilization is already a percent (1.0 is 1%); used_ratio is 0..1.
    ratio = raw.get("utilization") is None
    value = raw.get("used_ratio") if ratio else raw.get("utilization")
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return None
    if ratio:
        pct *= 100
    if pct < 0:
        return None
    return max(0.0, min(100.0, pct))


def parse_usage_payload(data: dict) -> dict:
    """Claude Code's /api/oauth/usage windows. Utilization is a percent, 0..100."""
    data = data if isinstance(data, dict) else {}
    windows = []
    for key, label in (("five_hour", "5-hour"), ("seven_day", "Weekly"), ("seven_day_overage_included", "Weekly extra")):
        raw = data.get(key)
        pct = _window_percent(raw)
        if pct is None:
            continue
        reset = ""
        if isinstance(raw, dict):
            reset = str(raw.get("resets_at") or raw.get("resetsAt") or "")
        windows.append({"id": key, "label": label, "percent": pct, "resets_at": reset})
    peak = max((row["percent"] for row in windows), default=None)
    # Per-model weekly caps (seven_day_fable, _opus, _sonnet) stop only that
    # model, so they are shown but kept out of the routing peak.
    model_windows = []
    for key, raw in data.items():
        pct = _window_percent(raw)
        if not key.startswith("seven_day_") or key == "seven_day_overage_included" or pct is None:
            continue
        name = key[len("seven_day_"):].replace("_", " ").capitalize()
        reset = str(raw.get("resets_at") or raw.get("resetsAt") or "")
        model_windows.append({"id": key, "label": f"{name} weekly", "percent": pct, "resets_at": reset})
    return {
        "windows": windows,
        "model_windows": model_windows,
        "credit_usage_percent": peak,
        "five_hour_percent": next((row["percent"] for row in windows if row["id"] == "five_hour"), None),
        "weekly_percent": next((row["percent"] for row in windows if row["id"] == "seven_day"), None),
        "resets_at": next((row["resets_at"] for row in windows if row["resets_at"]), ""),
    }


def _profile_billing(profile: dict) -> dict:
    org = profile.get("organization") if isinstance(profile.get("organization"), dict) else {}
    account = profile.get("account") if isinstance(profile.get("account"), dict) else {}
    org_type = str(org.get("organization_type") or "")
    mapped = {
        "claude_max": "max",
        "claude_pro": "pro",
        "claude_team": "team",
        "claude_enterprise": "enterprise",
    }.get(org_type, org_type)
    return {
        "fetched_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "subscription_type": mapped,
        "organization_type": org_type,
        # Tells Max (5x) from Ultra (20x), which share organization_type.
        "rate_limit_tier": str(org.get("rate_limit_tier") or "")[:64],
        "plan_type": mapped or "Claude",
        "email": str(account.get("email") or account.get("email_address") or ""),
        "account_id": str(account.get("uuid") or ""),
        "organization_uuid": str(org.get("uuid") or ""),
        "last_error": "",
    }


async def fetch_profile(token: str) -> dict | None:
    if not token:
        return None
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(
                settings.claude_api_base.rstrip("/") + "/api/oauth/profile",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                    "Cache-Control": "no-cache",
                },
            )
    except httpx.HTTPError:
        return None
    if r.status_code != 200:
        return None
    try:
        data = r.json()
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


async def fetch_usage(token: str) -> tuple[dict | None, str]:
    if not token:
        return None, "missing token"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(
                settings.claude_api_base.rstrip("/") + "/api/oauth/usage",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json",
                    "anthropic-beta": "oauth-2025-04-20",
                    "Cache-Control": "no-cache",
                },
            )
    except httpx.HTTPError:
        return None, "usage request failed"
    if r.status_code != 200:
        return None, f"usage http {r.status_code}"
    try:
        data = r.json()
    except json.JSONDecodeError:
        return None, "usage was not json"
    if not isinstance(data, dict):
        return None, "usage was not an object"
    return parse_usage_payload(data), ""


def _store_billing(cred_id: int, billing: dict) -> dict:
    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred_id,))
    if not row:
        return billing
    extra = accounts.cred_extra(row)
    extra["billing"] = billing
    if billing.get("email") and not extra.get("email"):
        extra["email"] = str(billing["email"])[:254]
    if billing.get("account_id") and not extra.get("account_id"):
        extra["account_id"] = str(billing["account_id"])[:128]
    if billing.get("organization_uuid"):
        extra["organization_uuid"] = str(billing["organization_uuid"])[:128]
    if billing.get("subscription_type"):
        extra["subscription_type"] = str(billing["subscription_type"])[:32]
    source = db.fetchone("SELECT config FROM sources WHERE id=?", (row["source_id"],))
    try:
        cfg = json.loads((source["config"] if source else None) or "{}")
    except json.JSONDecodeError:
        cfg = {}
    guard_enabled = cfg.get("offpool_usage_guard", True) is not False
    extra, held_until, last_pct = apply_usage_guard(row, extra, billing, enabled=guard_enabled)
    extra["billing"] = billing
    accounts.update_extra(cred_id, extra, last_usage_percent=last_pct, usage_percent_at=db.now(), pool_held_until=held_until)
    return billing


async def refresh_quota(cred, *, force: bool = False) -> dict | None:
    return await shield_refresh(_refresh_quota(cred, force=force))


async def _refresh_quota(cred, *, force: bool = False) -> dict | None:
    async with _refresh_lock(int(cred["id"])):
        row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred["id"],))
        if not row or row["disabled"]:
            return None
        extra = accounts.cred_extra(row)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        # Fresh by checked_at, stamped on failures too: a failing account is
        # retried once per USAGE_TTL, not on every call.
        if not force and creds.usage_fresh(billing, USAGE_TTL):
            return billing
        if extra.get("refresh_token"):
            exp = extra.get("expires_at")
            when = _parse_ts(str(exp or ""))
            if not when or when <= datetime.now(timezone.utc) + REFRESH_WINDOW:
                if await _refresh_one_unlocked(row):
                    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred["id"],))
                    if not row or row["disabled"]:
                        return None
                    extra = accounts.cred_extra(row)
        token = _bearer(row, extra)
        if not token:
            return _store_billing(row["id"], {**billing, "last_error": "missing key", "checked_at": db.now()})
        if creds.usage_fresh({"checked_at": billing.get("profile_at")}, PROFILE_TTL):
            profile, (parsed, err) = None, await fetch_usage(token)
            if parsed is not None and restarted(billing, parsed, time.time()):
                profile = await fetch_profile(token)
        else:
            profile, (parsed, err) = await asyncio.gather(fetch_profile(token), fetch_usage(token))
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if not profile and parsed is None:
            # Keep the last good figures; only the error and the check time change.
            return _store_billing(row["id"], {"fetched_at": "", **billing, "last_error": err or "usage unavailable",
                                              "checked_at": now})
        merged = dict(billing)
        merged["checked_at"] = now
        if profile:
            merged.update(_profile_billing(profile))
            merged["profile_at"] = now
        if parsed is not None:
            merged.update(parsed)
            merged["last_error"] = ""
            merged["fetched_at"] = now
        elif err:
            merged["last_error"] = err
        return _store_billing(row["id"], merged)


async def exchange_code(code: str, verifier: str, state: str) -> dict:
    body = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": settings.claude_manual_redirect_url,
        "client_id": settings.claude_client_id,
        "code_verifier": verifier,
        "state": state,
    }
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.post(
            settings.claude_token_url,
            json=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
    try:
        data = r.json()
    except json.JSONDecodeError:
        data = {}
    if r.status_code != 200 or not isinstance(data, dict) or not data.get("access_token"):
        err = data.get("error") if isinstance(data, dict) else None
        message = ""
        if isinstance(err, dict):
            message = str(err.get("message") or err.get("code") or "")
        elif isinstance(err, str):
            message = err
        if r.status_code == 401:
            raise ValueError(message or "Authentication failed: invalid authorization code")
        raise ValueError(message or "Token exchange failed")
    return data


async def complete_login(raw_code: str, verifier: str, expected_state: str, donated_by: int, *,
                         pending: dict | None = None) -> tuple[int | None, str]:
    code, state = parse_manual_code(raw_code)
    if not code or not state:
        return None, "Paste the full code Claude shows, including the part after #."
    if not expected_state or not hmac.compare_digest(state.encode(), expected_state.encode()) or not verifier:
        return None, "Claude sign-in expired or did not match this session. Start again."
    try:
        tokens = await exchange_code(code, verifier, state)
    except ValueError as exc:
        return None, str(exc) or "Could not finish Claude sign-in."
    except httpx.HTTPError:
        return None, "Could not reach Claude. Try again shortly."
    profile = await fetch_profile(str(tokens.get("access_token") or ""))
    if pending is not None and not logins.claim(donated_by, "claude", pending):
        return None, "That Claude sign-in expired, was cancelled or was replaced."
    sid = ensure_claude_source()
    cred_id = store_tokens(sid, tokens, donated_by, profile=profile if isinstance(profile, dict) else None)
    if profile:
        try:
            _store_billing(cred_id, _profile_billing(profile))
        except Exception:
            pass
    return cred_id, ""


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
        revoked_grant(row, extra, "claude", disable_credential)
        return False
    body = {
        "grant_type": "refresh_token",
        "refresh_token": rt,
        "client_id": settings.claude_client_id,
        "scope": str(extra.get("scope") or " ".join(SCOPES)),
    }
    try:
        r = await http_pool.client(30).post(
            settings.claude_token_url,
            json=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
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
        if _oauth_revoked(r.status_code, data if isinstance(data, dict) else {}):
            revoked_grant(row, extra, "claude", disable_credential, oauth_reason(r.status_code, data))
        else:
            note_failure(row["id"], cooldown_seconds=60 if r.status_code == 429 else 30)
        return False
    # A missing or malformed refresh_token means the grant was not rotated.
    new_rt = data["refresh_token"] if isinstance(data.get("refresh_token"), str) and data["refresh_token"] else rt
    extra["access_token"] = data["access_token"]
    extra["refresh_token"] = new_rt
    extra["expires_at"] = _expires_at(data.get("expires_in"))
    extra["auth_kind"] = "oauth"
    if data.get("scope"):
        extra["scope"] = str(data["scope"])
    ident = _account_from_token(data)
    for key in ("account_id", "email", "organization_uuid"):
        if ident.get(key) and not extra.get(key):
            extra[key] = ident[key]
    return await durable_call(
        persist_rotated,
        _cas_update_tokens,
        int(row["id"]),
        row["extra"],
        encrypt(data["access_token"]),
        extra,
        {
            "access_token": extra["access_token"],
            "refresh_token": extra["refresh_token"],
            "expires_at": extra["expires_at"],
            "auth_kind": "oauth",
        },
    )


async def refresh_one(cred) -> bool:
    async def run():
        async with _refresh_lock(int(cred["id"])):
            return await _refresh_one_unlocked(cred)

    return await shield_refresh(run())


async def refresh_pool_quota(*, force: bool = False) -> None:
    rows = await asyncio.to_thread(
        db.fetchall,
        "SELECT c.* FROM credentials c JOIN sources s ON s.id=c.source_id WHERE s.type='claude' AND c.disabled=0"
    )
    if rows:
        await pool_refresh.sweep("claude", rows, lambda c: refresh_quota(c, force=force), "Claude quota refresh", ttl=USAGE_TTL, force=force)


def _due_accounts(rows) -> tuple[list, list, list[float]]:
    """The accounts whose token is due, those of them a request waits for
    (pool_refresh.URGENT), and when each account comes due."""
    now = datetime.now(timezone.utc)
    soon, urgent_by = now + REFRESH_WINDOW, now + pool_refresh.URGENT
    due, urgent, due_at = [], [], []
    for cred in rows:
        extra = accounts.cred_extra(cred)
        if not extra.get("refresh_token"):
            continue
        when = _parse_ts(str(extra.get("expires_at") or ""))
        if not when or when <= soon:
            due.append(cred)
            if not when or when <= urgent_by:
                urgent.append(cred)
        due_at.append((when - REFRESH_WINDOW).timestamp() if when else 0.0)
    return due, urgent, due_at


async def refresh_due(rows=None) -> bool:
    """Refresh every due token; True when one was due. rows: a request's pool,
    rescanned only once one of them changed or came due (pool_refresh.scan_due);
    it waits only for urgent tokens and returns True when it did
    (pool_refresh.refresh_tokens)."""
    if rows is not None:
        if not pool_refresh.scan_due("claude", rows):
            return False
        due, urgent, due_at = await asyncio.to_thread(_due_accounts, rows)
        pool_refresh.scanned("claude", rows, due_at)
        return await pool_refresh.refresh_tokens("claude", due, urgent, refresh_one, "Claude OAuth refresh")
    rows = await asyncio.to_thread(
        db.fetchall,
        "SELECT c.* FROM credentials c JOIN sources s ON s.id=c.source_id WHERE s.type='claude' AND c.disabled=0",
    )
    due, _urgent, due_at = await asyncio.to_thread(_due_accounts, rows)
    pool_refresh.scanned("claude", rows, due_at)
    if due:
        await pool_refresh.each(due, refresh_one, "Claude OAuth refresh", limit=pool_refresh.TOKEN_CONCURRENCY)
    return bool(due)


async def revoke_remote(cred) -> None:
    # Where this database does not own the tokens (dev on pooled rows) a
    # revoke would sign the real account out everywhere.
    if not settings.oauth_refresh_enabled:
        return
    extra = accounts.cred_extra(cred)
    token = extra.get("refresh_token") or extra.get("access_token")
    if not token:
        return
    hint = "refresh_token" if extra.get("refresh_token") else "access_token"
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await client.post(
                settings.claude_token_url.rstrip("/") + "/revoke",
                json={"token": token, "token_type_hint": hint, "client_id": settings.claude_client_id},
                headers={"Content-Type": "application/json"},
            )
    except httpx.HTTPError:
        return


def claude_own_access(user_id: int) -> dict:
    return creds.own_access(ensure_claude_source(), user_id, credential_is_authed)


def _claude_live(row) -> bool:
    return creds.live_row(row, credential_is_authed)


def claude_access_state(user_id: int) -> dict:
    return pool_policy.with_open_access(user_id, "claude", claude_own_access(user_id), _claude_live)


def user_has_claude(user_id: int) -> bool:
    return claude_access_state(user_id)["ok"]


note_pool_invoke = creds.note_pool_invoke


def _json_body(payload: dict) -> bytes:
    """The bytes httpx's json= would send (agent transcripts run to megabytes:
    encoded off the loop)."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


async def fetch_catalog() -> list[str]:
    cached = cached_models(300.0)
    if cached is not None:
        return cached
    rows: list[dict] = []
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get("https://downloads.claude.ai/model-catalog/v1/catalog.json")
            if r.status_code == 200 and isinstance(r.json(), dict):
                rows = parse_catalog_payload(r.json())
    except (httpx.HTTPError, json.JSONDecodeError, ValueError):
        rows = []
    return _remember_models(rows)


class ClaudeSource:
    type_id = "claude"

    def __init__(self, row, cfg: dict, creds):
        self.source_id = row["id"]
        self.name = row["name"]
        self.cfg = cfg
        self.creds = list(creds)

    def _pick(self, exclude: set[int] | None = None, prefer_id: int | None = None, owner_id: int | None = None, hint_id: int | None = None, primary_id: int | None = None, why: list | None = None):
        now = datetime.now(timezone.utc)
        return pick_account(
            self.creds,
            kind="claude",
            exclude=exclude,
            is_held=lambda c: is_held(c, now),
            is_authed=credential_is_authed,
            prefer_id=prefer_id,
            owner_id=owner_id,
            hint_id=hint_id,
            primary_id=primary_id,
            why=why,
        )

    async def models(self, *, user_id: int | None = None) -> list[str]:
        names = await fetch_catalog()
        return names or list(CLAUDE_MODELS)

    async def _post(self, client: httpx.AsyncClient, token: str, payload: dict):
        url = settings.claude_api_base.rstrip("/") + "/v1/messages"
        # The beta set is a fixed field of a thread: every threaded request
        # sends the same one, an unthreaded fallback the plain one.
        beta = f"{_BETA},{claude_thread.BETA}" if "thread" in payload else _BETA
        # Streaming send: the body stays unread until the translator iterates
        # it, so the first event reaches the client as Anthropic produces it
        # and a cancelled request stops generation promptly. client.post would
        # buffer the whole SSE response before returning.
        req = client.build_request("POST", url, headers=_chat_headers(token, beta),
                                   content=await asyncio.to_thread(_json_body, payload))
        return await client.send(req, stream=True)

    async def chat(self, body: dict, *, session_id: str | None = None, user_id: int | None = None, affinity_id: str | None = None) -> ChatResult:
        rows = await pool_refresh.pool_rows(self.source_id, refresh_due)
        pool_refresh.start("claude", refresh_pool_quota)
        with db.read_memo():
            self.creds = await asyncio.to_thread(pool_policy.filter_credentials, rows, "claude", user_id)
            tried: set[int] = set()
            attempts: list[dict] = []
            last = ChatResult(status=503, body={"error": {"message": "No Claude accounts in the pool"}})
            requested = str(body.get("model") or CLAUDE_MODELS[0])
            upstream = upstream_id(requested)
            want_stream = bool(body.get("stream"))
            try:
                payload = build_messages_payload(body, upstream)
            except UnsupportedInput as exc:
                return exc.result(upstream)
            prefer_id, hint_id, primary_id = await asyncio.to_thread(
                pool_refresh.pins, "claude", session_id, affinity_id, user_id)
        failover = Failover()
        why: list = []
        while True:
            picked = self._pick(exclude=tried, prefer_id=prefer_id, owner_id=user_id, hint_id=hint_id, primary_id=primary_id, why=why)
            if not picked:
                if not tried:
                    last = explain_empty("claude", why, user_id=user_id)
                if attempts and last.credential_id == attempts[-1].get("credential_id"):
                    attempts.pop()
                last.attempts = attempts
                return last
            cred, extra = picked
            tried.add(int(cred["id"]))
            pool_refresh.note_invoke(note_pool_invoke, cred["id"])
            token = _bearer(cred, extra)
            client = http_pool.client(httpx.Timeout(300.0, connect=15.0))
            resp = None
            stream_reserved = False
            try:
                reserve(cred["id"])
                send, mode = claude_thread.plan(session_id, int(cred["id"]), payload)
                resp = await self._post(client, token, send)
                status = resp.status_code
                if status == 401 and extra.get("refresh_token"):
                    # Read the reason first: a failed refresh reports it below.
                    await http_pool.read_error_body(resp)
                    await resp.aclose()
                    ok = await refresh_one(cred)
                    if ok:
                        attempts.append({"credential_id": cred["id"], "status": 401, "usage": {}})
                        row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred["id"],))
                        if row is None:
                            continue
                        extra = accounts.cred_extra(row)
                        token = _bearer(cred, extra)
                        resp = await self._post(client, token, send)
                        status = resp.status_code
                # Thread refusals happen before the model runs and cost no
                # tokens: replay the full conversation into a new thread, or
                # send it without one where threads are not available.
                while mode and status in (400, 404):
                    raw = (await http_pool.read_error_body(resp)).decode("utf-8", errors="replace")
                    retry = claude_thread.fallback(mode, status, raw, int(cred["id"]))
                    if retry is False:
                        break
                    await resp.aclose()
                    send, mode = (claude_thread.create_body(payload), "create") if retry == "create" else (payload, None)
                    resp = await self._post(client, token, send)
                    status = resp.status_code
                if status == 400:
                    raw = (await http_pool.read_error_body(resp)).decode("utf-8", errors="replace")
                    await resp.aclose()
                    message = _error_message(raw) or "Claude rejected the request"
                    if _signature_retryable(raw):
                        # Rewriting the client's history behind its back is
                        # forbidden: surface the signature rejection so the
                        # caller can start a fresh conversation instead.
                        message = (
                            "Claude rejected the thinking signatures saved in this conversation's history "
                            "(they expire and cannot be replayed). Start a new conversation, or resend the "
                            "turn without the stored thinking blocks."
                        )
                    last = ChatResult(
                        status=400,
                        body={"error": {"message": message}},
                        credential_id=cred["id"],
                        model=fuse_id(upstream),
                    )
                    last.attempts = attempts
                    return last
                if status != 200:
                    # Keep Anthropic's reason (rate limit, overload) and its
                    # Retry-After: the chat loop backs off on it and the user
                    # sees why the request failed, not just a status code.
                    try:
                        raw = (await http_pool.read_error_body(resp)).decode("utf-8", errors="replace")
                    except Exception:
                        raw = ""
                    detail = _error_message(raw)
                    retry_after = str(resp.headers.get("retry-after") or "").strip()
                    await resp.aclose()
                    # error.type / details.error_code and the unified
                    # subscription headers tell a 5-hour or weekly cap from a
                    # per-minute limit; provider_errors reads them.
                    error = {"message": f"Claude request failed ({status})" + (f": {detail[:300]}" if detail else "")}
                    error.update(_error_fields(raw))
                    last = ChatResult(
                        status=status,
                        body={"error": error, "_fuse_headers": provider_errors.keep_headers(getattr(resp, "headers", None))},
                        credential_id=cred["id"],
                        model=fuse_id(upstream),
                        response_headers={"Retry-After": retry_after} if retry_after else {},
                    )
                    if status == 401:
                        if auth_failure_confirmed(cred["id"]):
                            disable_credential(cred["id"], extra=cred.get("extra"))
                        last.status = 502
                        last.body = {"error": {"message": "Claude rejected the configured account" + (f": {detail[:300]}" if detail else "")}}
                        attempts.append({"credential_id": cred["id"], "status": status, "usage": {}})
                        last.attempts = attempts
                        continue
                    info = provider_errors.classify("claude", status, last.body) if status in (403, 429) else None
                    limited = status == 429 or (info and info["kind"] in ("rate_limit", "usage_exhausted", "insufficient_balance"))
                    if limited or (
                        status in (500, 502, 503, 529) and failover.server_error(cred["id"], status, 15)
                    ):
                        if limited:
                            note_failure(cred["id"], cooldown_seconds=provider_errors.cooldown(info, 60), limit=True)
                        attempts.append({"credential_id": cred["id"], "status": status, "usage": {}})
                        last.attempts = attempts
                        continue
                    last.attempts = attempts
                    return last
                reply: dict = {}
                remember = partial(claude_thread.record, session_id, int(cred["id"]), payload, mode, reply)
                if want_stream:
                    collected: dict = {}
                    stream = UsageStream(_translated_stream(resp, upstream, collected, reply), collected,
                                         cleanup=(resp.aclose,))
                    stream_reserved = True
                    failover.served()
                    return self._stream_result(stream, collected, cred, session_id, fuse_id(upstream), attempts, remember)
                obj = await _aggregate(resp, upstream, reply)
                if isinstance(obj.get("error"), dict):
                    # A 200 stream can have generated (and billed) before it broke.
                    usage = obj.pop("_fuse_usage")
                    if usage.get("failure_phase") == "pre_generation" and failover.server_error(cred["id"], 502, 60):
                        last = ChatResult(status=502, body=obj, usage=usage, credential_id=cred["id"], model=fuse_id(upstream))
                        attempts.append({"credential_id": cred["id"], "status": 502, "usage": usage})
                        continue
                    return ChatResult(status=obj["error"]["code"], body=obj, usage=usage,
                                      credential_id=cred["id"], model=fuse_id(upstream), attempts=attempts)
                usage = reply.pop("usage", obj.get("usage"))
                failover.served()
                await asyncio.to_thread(bind, "claude", session_id, cred["id"])
                remember()
                last = ChatResult(status=200, body=obj, usage=usage if isinstance(usage, dict) else {}, credential_id=cred["id"], model=fuse_id(upstream))
                last.attempts = attempts
                return last
            except httpx.HTTPError as exc:
                failed = 504 if isinstance(exc, httpx.TimeoutException) else 502
                if resp is not None:
                    try:
                        await resp.aclose()
                    except Exception:
                        pass
                phase = "response_received" if resp is not None and resp.status_code == 200 else transport_phase(exc)
                if (want_stream or phase == "pre_generation") and failover.server_error(cred["id"], failed, 15, phase=phase):
                    attempts.append({"credential_id": cred["id"], "status": failed, "usage": {}})
                    continue
                return ChatResult(status=failed, body={"error": {"message": f"Claude request failed ({type(exc).__name__})"}},
                                  usage={"failure_phase": phase}, credential_id=cred["id"], model=fuse_id(upstream), attempts=attempts)
            finally:
                if not stream_reserved:
                    release(cred["id"])

    def _stream_result(self, stream, collected: dict, cred, session_id: str | None, model: str, attempts: list[dict], remember=None) -> ChatResult:
        cid = cred["id"]

        async def _bind_on_finish():
            try:
                async for chunk in stream:
                    yield chunk
            finally:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
                status = (collected or {}).get("stream_status")
                if status == "complete":
                    if remember is not None:
                        remember()
                    await asyncio.to_thread(bind, "claude", session_id, cid)
                elif status == "failed":
                    note_failure(cid, cooldown_seconds=5, affinity_safe=True)

        wrapped = UsageStream(_bind_on_finish(), collected, on_close=lambda: release(cid), cleanup=(stream.aclose,))
        result = ChatResult(status=200, stream=wrapped, credential_id=cid, model=model)
        result.attempts = attempts
        return result
