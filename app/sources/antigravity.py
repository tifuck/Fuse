"""Google Antigravity subscription pool.

Browser PKCE mirrors `agy acp --login`: the user authorizes in Google's
browser consent screen and pastes back the landing URL or authorization code.
Every request to Cloud Code Assist and Google's OAuth endpoints carries the
CLI's own headers in its wire order (see antigravity_payload); chat posts to
`v1internal:streamGenerateContent?alt=sse`. Probes read quota and catalog
only — never a completion. Beside chat, an account sends what an open CLI
sends and nothing else: its start, a title request per conversation, a
quota read after a turn and its 60-second ticker (see TICK). The one read
without a chat: an idle account's quota once it shows a spent or reset
window (see STALE_QUOTA_TTL).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .. import accounts, db, provider_errors
from ..async_work import durable_call
from ..config import settings
from ..crypto import encrypt
from ..providers import auth_flows, creds, logins
from ..providers.spec import catalog_forced
from ..proxy import UsageStream, interrupted_usage, transport_phase
from . import http_pool, pool_policy, pool_refresh
from .antigravity_catalog import (
    ANTIGRAVITY_MODELS,
    ANTIGRAVITY_MODEL_META,
    _meta_for,
    _remember_models,
    cached_models,
    catalog_read,
    default_effort,
    efforts_for,
    fuse_id,
    is_antigravity_model,
    model_label,
    model_window,
    parse_available_models,
    resolve_wire_model,
    upstream_id,
)
from .antigravity_payload import (
    CONSUMER_PROJECT,
    _api_headers,
    _chat_headers,
    build_generate_payload,
    build_title_payload,
    new_conversation,
    trajectory_steps,
    wire_headers,
)
from .antigravity_stream import (
    _aggregate,
    _error_fields,
    _error_message,
    _translated_stream,
)
from .antigravity_version import GO_USER_AGENT, user_agent
from .base import ChatResult, UnsupportedInput
from .grok import apply_usage_guard, is_held as credential_is_held
from .pool_pick import Failover, auth_failure_confirmed, explain_empty, note_failure, pick_account, release, reserve
from .pool_session import bind
from .token_store import (
    dead_grant, oauth_reason, persist_rotated, reread, revoked_grant, shield_refresh,
)

logger = logging.getLogger(__name__)

# How long agy's quota cache holds a read (captured: a turn ending 57 s after
# a read skips it, one ending 79 s after rereads).
USAGE_TTL = 60
REFRESH_WINDOW = timedelta(minutes=5)
_refresh_locks: dict[int, asyncio.Lock] = {}

SCOPES = (
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/cclog",
    "https://www.googleapis.com/auth/experimentsandconfigs",
    "https://www.googleapis.com/auth/aicode",
    "openid",
)

_TOS_REASONS = frozenset({"UNSUPPORTED_CLIENT", "GOOGLE_TOS_NOT_SUPPORTED_BY_CLIENT"})


def _refresh_lock(cred_id: int) -> asyncio.Lock:
    return creds.refresh_lock(_refresh_locks, cred_id)


disable_credential = creds.disable_credential
note_pool_invoke = creds.note_pool_invoke


def ensure_antigravity_source() -> int:
    return creds.ensure_source("antigravity", "Antigravity")


def _api_base() -> str:
    return (settings.antigravity_api_base or "https://daily-cloudcode-pa.googleapis.com").rstrip("/")


def _host_of(url: str) -> str:
    return urlparse(url).netloc


async def _api_post(client: httpx.AsyncClient, path: str, token: str, payload: dict) -> httpx.Response:
    """A Cloud Code Assist JSON POST with exactly the CLI's header set in
    Go's wire order (no httpx defaults such as `Accept: */*`)."""
    url = f"{_api_base()}/{path}"
    content = _json_body(payload)
    req = client.build_request("POST", url, headers=_api_headers(token), content=content)
    req.headers = httpx.Headers(wire_headers(_api_headers(token), _host_of(url), len(content)))
    return await client.send(req)


async def _go_post(client: httpx.AsyncClient, url: str, fields: dict) -> httpx.Response:
    """A form POST as the CLI's Go oauth2 client sends it: Go's own
    User-Agent, the fields in Go's sorted order, nothing else."""
    content = urlencode(sorted(fields.items())).encode()
    headers = {"User-Agent": GO_USER_AGENT, "Content-Type": "application/x-www-form-urlencoded"}
    req = client.build_request("POST", url, headers=headers, content=content)
    req.headers = httpx.Headers(wire_headers(headers, _host_of(url), len(content)))
    return await client.send(req)


async def _go_get(client: httpx.AsyncClient, url: str, token: str = "") -> httpx.Response:
    headers = {"User-Agent": GO_USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = client.build_request("GET", url, headers=headers)
    req.headers = httpx.Headers(wire_headers(headers, _host_of(url), None))
    return await client.send(req)


async def _cli_get(client: httpx.AsyncClient, url: str, token: str) -> httpx.Response:
    """A GET as the CLI's own client sends it (its User-Agent, no body headers)."""
    headers = {"User-Agent": user_agent(), "Authorization": f"Bearer {token}"}
    req = client.build_request("GET", url, headers=headers)
    req.headers = httpx.Headers(wire_headers(headers, _host_of(url), None))
    return await client.send(req)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _pkce_pair() -> tuple[str, str]:
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


def authorize_url(*, challenge: str, state: str) -> str:
    query = urlencode(
        {
            "access_type": "offline",
            "client_id": settings.antigravity_client_id,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "prompt": "consent",
            "redirect_uri": settings.antigravity_redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "state": state,
        }
    )
    return f"{settings.antigravity_authorize_url}?{query}"


def start_login() -> dict:
    verifier, challenge = _pkce_pair()
    state = _b64url(secrets.token_bytes(32))
    return {
        "auth_url": authorize_url(challenge=challenge, state=state),
        "verifier": verifier,
        "state": state,
    }


def parse_callback_input(raw: str) -> tuple[str, str]:
    """Extract (code, state) from a pasted redirect URL, query string, code#state, or bare code."""
    text = (raw or "").strip()
    if not text:
        return "", ""
    if "://" in text:
        parsed = urlparse(text)
        qs = parse_qs(parsed.query)
        code = (qs.get("code") or [""])[0].strip()
        state = (qs.get("state") or [""])[0].strip()
        return code, state
    if "code=" in text:
        qs = parse_qs(text.lstrip("?"))
        code = (qs.get("code") or [""])[0].strip()
        state = (qs.get("state") or [""])[0].strip()
        return code, state
    if "#" in text:
        code, _, state = text.partition("#")
        return code.strip(), state.strip()
    return text, ""


def _parse_ts(ts: str) -> datetime | None:
    return creds.parse_ts(ts, strip_offset=False)


def _expires_at(expires_in) -> str:
    try:
        secs = max(60, int(expires_in))
    except (TypeError, ValueError):
        secs = 3600
    return (datetime.now(timezone.utc) + timedelta(seconds=secs)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _client_metadata() -> dict:
    # The body agy sends: ClientMetadata.ideType (the ANTIGRAVITY enum). Fuse
    # identifies itself in the HTTP User-Agent, not here.
    return {"ideType": "ANTIGRAVITY"}


def _json_body(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _bearer(cred, extra: dict | None = None) -> str:
    ex = extra if isinstance(extra, dict) else accounts.cred_extra(cred)
    tok = str(ex.get("access_token") or "").strip()
    if tok:
        return tok
    return accounts.cred_secret(cred)


def account_email(extra: dict) -> str:
    if not isinstance(extra, dict):
        return ""
    return str(extra.get("email") or "").strip()


def credential_is_authed(cred, extra: dict | None = None) -> bool:
    if not cred or cred["disabled"]:
        return False
    ex = extra if isinstance(extra, dict) else accounts.cred_extra(cred)
    if not _bearer(cred, ex):
        return False
    if ex.get("refresh_revoked"):
        exp = _parse_ts(str(ex.get("expires_at") or ""))
        if exp and exp <= datetime.now(timezone.utc):
            return False
    return True


def is_held(cred, now: datetime | None = None) -> bool:
    return credential_is_held(cred, now)


def billing_has_subscription(billing) -> bool:
    if not isinstance(billing, dict):
        return False
    if billing.get("tier_id") or billing.get("project_id") or billing.get("plan_type"):
        return True
    return bool(billing.get("windows"))


def _oauth_revoked(status: int, data: dict) -> bool:
    if status not in (400, 401):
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


def _store_billing(cred_id: int, billing: dict, *, plan_type: str = "", project_id: str = "", tier_id: str = "") -> dict:
    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred_id,))
    if not row:
        return billing
    extra = accounts.cred_extra(row)
    extra["billing"] = billing
    if plan_type:
        extra["plan_type"] = plan_type
    if project_id:
        extra["project_id"] = project_id
    extra["tier_id"] = tier_id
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


def store_tokens(
    source_id: int,
    tokens: dict,
    donated_by: int | None,
    label: str = "",
    *,
    profile: dict | None = None,
) -> int:
    profile = profile if isinstance(profile, dict) else {}
    access = str(tokens.get("access_token") or "").strip()
    refresh = str(tokens.get("refresh_token") or "").strip()
    expires_at = _expires_at(tokens.get("expires_in"))
    email = str(profile.get("email") or "").strip()
    account_id = str(profile.get("account_id") or profile.get("sub") or profile.get("id") or email or "").strip()
    project_id = str(profile.get("project_id") or "").strip()
    tier_id = str(profile.get("tier_id") or "").strip()
    plan_type = str(profile.get("plan_type") or "").strip()

    extra = {
        "auth_kind": "oauth",
        "access_token": access,
        "refresh_token": refresh,
        "expires_at": expires_at,
        "scope": str(tokens.get("scope") or " ".join(SCOPES)),
        "account_id": account_id,
        "email": email,
        "project_id": project_id,
        "tier_id": tier_id,
        "plan_type": plan_type,
        "billing": {
            "plan_type": plan_type or "Antigravity",
            "tier_id": tier_id,
            "tier_checked_at": db.now() if tier_id else "",
            "project_id": project_id,
            "windows": [],
            "checked_at": db.now(),
        },
    }
    chosen_label = (label or email or "Antigravity account")[:80]

    existing_id = None
    if account_id or email:
        for row in db.fetchall("SELECT id, extra FROM credentials WHERE source_id=? AND donated_by IS ?",
                               (source_id, donated_by)):
            prev = accounts.cred_extra(row)
            prev_aid = str(prev.get("account_id") or "").strip()
            prev_email = str(prev.get("email") or "").strip()
            if (account_id and prev_aid and prev_aid == account_id) or (
                email and prev_email and prev_email.lower() == email.lower()
            ):
                existing_id = int(row["id"])
                if not refresh and prev.get("refresh_token"):
                    extra["refresh_token"] = prev["refresh_token"]
                break

    if existing_id is not None:
        with db.tx() as conn:
            conn.execute(
                "UPDATE credentials SET label=?, secret=?, extra=?, disabled=0 WHERE id=? AND donated_by IS ?",
                (chosen_label, encrypt(access), encrypt(json.dumps(extra)), existing_id, donated_by),
            )
        return existing_id

    return accounts.add_credential(
        source_id,
        chosen_label,
        access,
        donated_by=donated_by,
        extra=extra,
    )


async def exchange_code(code: str, verifier: str) -> dict:
    if not settings.antigravity_client_secret:
        raise ValueError("Antigravity OAuth is not configured: set ANTIGRAVITY_CLIENT_SECRET in .env.")
    data = {
        "client_id": settings.antigravity_client_id,
        "client_secret": settings.antigravity_client_secret,
        "code": code,
        "code_verifier": verifier,
        "grant_type": "authorization_code",
        "redirect_uri": settings.antigravity_redirect_uri,
    }
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await _go_post(client, settings.antigravity_token_url, data)
    try:
        payload = resp.json()
    except Exception:
        payload = {"error": f"http_{resp.status_code}", "error_description": resp.text[:200]}
    if resp.status_code >= 400:
        msg = str(payload.get("error_description") or payload.get("error") or f"HTTP {resp.status_code}")
        raise ValueError(f"Google rejected the authorization code: {msg}")
    return auth_flows.oauth_tokens(payload)


async def fetch_userinfo(access_token: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await _go_get(client, settings.antigravity_userinfo_url, access_token)
        if resp.status_code == 200:
            data = resp.json()
            if isinstance(data, dict):
                return data
    except Exception:
        logger.debug("Antigravity userinfo read failed", exc_info=True)
    return {}


async def load_code_assist(access_token: str, project_id: str = "") -> tuple[int, dict]:
    body: dict = {"metadata": _client_metadata()}
    if project_id:
        body["cloudaicompanionProject"] = project_id
    async with httpx.AsyncClient(timeout=20) as client:
        resp = await _api_post(client, "v1internal:loadCodeAssist", access_token, body)
    try:
        data = resp.json()
    except Exception:
        data = {"error": {"message": resp.text[:300]}}
    return resp.status_code, data if isinstance(data, dict) else {}


def _extract_load_info(data: dict) -> tuple[dict, str]:
    project = str(data.get("cloudaicompanionProject") or data.get("cloudaicompanion_project") or "").strip()
    paid = data.get("paidTier") or data.get("paid_tier")
    cur = data.get("currentTier") or data.get("current_tier")
    tier = paid if isinstance(paid, dict) and (paid.get("id") or paid.get("name")) else (cur if isinstance(cur, dict) else {})
    tier_id = str(tier.get("id") or "").strip()
    plan_name = str(tier.get("name") or data.get("g1Tier") or data.get("g1_tier") or tier_id or "").strip()

    ineligible = data.get("ineligibleTiers") or data.get("ineligible_tiers") or []
    reasons: list[tuple[str, str]] = []
    for item in ineligible if isinstance(ineligible, list) else []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("reasonCode") or item.get("reason_code") or "").strip().upper()
        msg = str(item.get("reasonMessage") or item.get("reason_message") or item.get("validationErrorMessage") or "").strip()
        if code or msg:
            reasons.append((code, msg))

    for code, msg in reasons:
        if code in _TOS_REASONS:
            return {}, f"Google rejected Fuse ({code}): {msg or 'client not supported'}."
    if not tier_id and not project and reasons:
        code, msg = reasons[0]
        return {}, f"This Google account is not eligible for Antigravity ({code or 'ineligible'}): {msg or 'finish onboarding in the official Antigravity app first'}."

    return {
        # Consumer accounts all serve from this project (what agy sends on every call).
        "project_id": project or CONSUMER_PROJECT,
        "tier_id": tier_id,
        "plan_type": plan_name or "Antigravity",
    }, ""


QUOTA_PATH = "v1internal:retrieveUserQuotaSummary"
AICODE_CONFIG_URL = "https://aicode.googleapis.com/v1alpha:fetchConfig"
CASCADE_NUXES_PATH = "v1internal/cascadeNuxes?page_size=1000"
MARKETPLACE_URLS = (
    "https://www.gstatic.com/antigravity/plugins/marketplace.json",
    "https://www.gstatic.com/antigravity/plugins-partners/marketplace.json",
)
# The interactive CLI's traffic beside its chat (captured from agy 1.5.21,
# 2026-12-01): the start burst before its first request; a title request
# beside each conversation's first model request; a quota read after a turn
# once the last one is USAGE_TTL old; and, while it stays open, a 60-second
# ticker sending fetchConfig, with fetchAvailableModels and loadCodeAssist on
# every sixth tick. Quitting sends one fetchUserInfo. No quota read while idle
# (except refresh_stale_quotas).
# A pool account runs as one open CLI from its first request until it has
# been idle SESSION_IDLE.
TICK = 60.0
HEARTBEAT_TICKS = 6
# shortcut: agy runs until its user quits it and a pool account never quits,
# so idleness ends its session; revisit once real session lengths are measured.
SESSION_IDLE = 30 * 60.0
_sessions: dict[int, float] = {}  # credential id -> monotonic time of its last request
_session_tasks: dict[int, asyncio.Task] = {}
_session_locks: dict[int, asyncio.Lock] = {}
_background: set[asyncio.Task] = set()
# Last-Modified of each marketplace file, sent back as agy does from its cache.
_marketplace_modified: dict[str, str] = {}


async def _quietly(call) -> tuple[int, dict]:
    """(status, JSON body) of a call the CLI makes beside its chat; a failure
    is status 0 and never the chat's failure."""
    try:
        resp = await call
    except httpx.HTTPError:
        return 0, {}
    try:
        data = resp.json()
    except ValueError:
        data = {}
    return resp.status_code, data if isinstance(data, dict) else {}


async def _marketplace_get(client: httpx.AsyncClient, url: str) -> None:
    """agy's plugin marketplace read: unauthenticated, its User-Agent without
    auth_method, revalidated against the copy it holds."""
    headers = {"User-Agent": user_agent(auth_method=""), "Cache-Control": "no-cache"}
    if url in _marketplace_modified:
        headers["If-Modified-Since"] = _marketplace_modified[url]
    req = client.build_request("GET", url, headers=headers)
    req.headers = httpx.Headers(wire_headers(headers, _host_of(url), None))
    try:
        resp = await client.send(req)
    except httpx.HTTPError:
        return
    if resp.headers.get("last-modified"):
        _marketplace_modified[url] = resp.headers["last-modified"]


def _avatar_url(userinfo: dict) -> str:
    url = str(userinfo.get("picture") or "")
    host = urlparse(url).hostname or ""
    return url if url.startswith("https://") and host.endswith(".googleusercontent.com") else ""


async def _start_burst(client: httpx.AsyncClient, token: str, project: str) -> tuple[int, dict]:
    """The CLI's start, call for call and phase by phase (a phase's calls go
    out together, as agy sends them). Returns the last good quota reply."""
    scoped = {"project": project}
    lca = {"metadata": _client_metadata()}

    def post(path: str, body: dict):
        return _quietly(_api_post(client, path, token, body))

    async def userinfo_then_avatar():
        _, info = await _quietly(_go_get(client, settings.antigravity_userinfo_url, token))
        if _avatar_url(info):
            await _quietly(_go_get(client, _avatar_url(info)))

    async def experiments_then_config():
        await post("v1internal:listExperiments", scoped)
        await asyncio.gather(*(_quietly(_cli_get(client, AICODE_CONFIG_URL, token)) for _ in range(2)))

    await asyncio.gather(userinfo_then_avatar(), post("v1internal:loadCodeAssist", lca))
    first, _, _, models = await asyncio.gather(
        post(QUOTA_PATH, scoped), post("v1internal:fetchAdminControls", scoped),
        post("v1internal:fetchUserInfo", scoped), post("v1internal:fetchAvailableModels", scoped),
    )
    await post("v1internal:loadCodeAssist", lca)
    *_, second = await asyncio.gather(
        userinfo_then_avatar(), experiments_then_config(), post("v1internal:fetchUserInfo", scoped), post(QUOTA_PATH, scoped),
    )
    _, last = await asyncio.gather(post("v1internal:loadCodeAssist", lca), post(QUOTA_PATH, scoped))
    await asyncio.gather(
        _quietly(_cli_get(client, f"{_api_base()}/{CASCADE_NUXES_PATH}", token)),
        *(_marketplace_get(client, url) for url in MARKETPLACE_URLS),
    )
    if models[0] == 200 and (rows := parse_available_models(models[1])):
        _remember_models(rows)
    return next((q for q in (last, second, first) if q[0] == 200), last)


def _session_live(cred_id: int, now: float) -> bool:
    task = _session_tasks.get(cred_id)
    return (task is not None and not task.done() and task.get_loop() is asyncio.get_running_loop()
            and now - _sessions.get(cred_id, 0.0) <= SESSION_IDLE)


async def _session_start(cred_id: int, token: str, project: str) -> bool:
    """Open this account's CLI session unless it has one: the start burst now,
    the heartbeat from then on. True when it opened one."""
    async with _session_locks.setdefault(cred_id, asyncio.Lock()):
        now = time.monotonic()
        if _session_live(cred_id, now):
            _sessions[cred_id] = now
            return False
        stale = _session_tasks.get(cred_id)
        if stale is not None and not stale.done() and stale.get_loop() is asyncio.get_running_loop():
            stale.cancel()  # idle past SESSION_IDLE but not yet woken to quit
        async with httpx.AsyncClient(timeout=20) as client:
            status, quota = await _start_burst(client, token, project or CONSUMER_PROJECT)
        if status == 200:
            try:
                row = await asyncio.to_thread(db.fetchone, "SELECT * FROM credentials WHERE id=?", (cred_id,))
                if row:
                    await asyncio.to_thread(_save_quota, row, _parse_quota_summary(quota), "")
            except Exception:
                logger.warning("Antigravity start quota could not be stored for credential %s", cred_id, exc_info=True)
        _sessions[cred_id] = time.monotonic()
        _session_tasks[cred_id] = asyncio.get_running_loop().create_task(_heartbeat(cred_id), name=f"antigravity-session-{cred_id}")
        return True


async def _heartbeat(cred_id: int) -> None:
    """The open CLI's 60-second ticker: fetchConfig every tick, its
    model-config refresh (fetchAvailableModels with loadCodeAssist) every
    sixth; an idle session quits as agy does, with one fetchUserInfo."""
    tick = 0
    try:
        while True:
            await asyncio.sleep(TICK)
            tick += 1
            row = await asyncio.to_thread(db.fetchone, "SELECT * FROM credentials WHERE id=?", (cred_id,))
            extra = accounts.cred_extra(row) if row else {}
            if not row or not credential_is_authed(row, extra):
                return
            token = _bearer(row, extra)
            project = str(extra.get("project_id") or "") or CONSUMER_PROJECT
            async with httpx.AsyncClient(timeout=20) as client:
                if time.monotonic() - _sessions.get(cred_id, 0.0) > SESSION_IDLE:
                    await _quietly(_api_post(client, "v1internal:fetchUserInfo", token, {"project": project}))
                    return
                calls = [_quietly(_cli_get(client, AICODE_CONFIG_URL, token))]
                if tick % HEARTBEAT_TICKS == 0:
                    calls += [_quietly(_api_post(client, "v1internal:fetchAvailableModels", token, {"project": project})),
                              _quietly(_api_post(client, "v1internal:loadCodeAssist", token, {"metadata": _client_metadata()}))]
                replies = await asyncio.gather(*calls)
            if len(replies) > 1 and replies[1][0] == 200 and (rows := parse_available_models(replies[1][1])):
                _remember_models(rows)
    finally:
        if _session_tasks.get(cred_id) is asyncio.current_task():
            _session_tasks.pop(cred_id, None)


async def _stream_post(client: httpx.AsyncClient, token: str, payload: dict):
    url = f"{_api_base()}/v1internal:streamGenerateContent?alt=sse"
    content = await asyncio.to_thread(_json_body, payload)
    req = client.build_request("POST", url, headers=_chat_headers(token), content=content)
    # Go's wire order, and none of httpx's own default headers.
    req.headers = httpx.Headers(wire_headers(_chat_headers(token), _host_of(url), len(content)))
    return await client.send(req, stream=True)


async def _title_request(token: str, payload: dict) -> None:
    """agy's title request, read to its end as agy reads it; its reply is unused."""
    resp = None
    try:
        resp = await _stream_post(http_pool.client(httpx.Timeout(120.0, connect=15.0)), token, payload)
        async for _ in resp.aiter_raw():
            pass
    except httpx.HTTPError:
        logger.debug("Antigravity title request failed", exc_info=True)
    finally:
        if resp is not None:
            await resp.aclose()


def _spawn(coro) -> None:
    task = asyncio.get_running_loop().create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


async def _quota_read(cred_id: int, *, force: bool) -> None:
    try:
        row = await asyncio.to_thread(db.fetchone, "SELECT * FROM credentials WHERE id=?", (cred_id,))
        if row:
            await refresh_quota(row, force=force)
    except Exception:
        logger.warning("Antigravity quota read failed for credential %s", cred_id, exc_info=True)


def _turn_done(cred_id: int, reply: dict) -> None:
    """A served request keeps the session open; a reply that ends the turn (no
    tool calls) rereads the quota as agy does after a turn (doRefreshQuota
    force=false: only when the stored read is older than USAGE_TTL)."""
    _sessions[cred_id] = time.monotonic()
    if not reply.get("tool_calls"):
        _spawn(_quota_read(cred_id, force=False))


# Trajectories whose ACLs were posted in this process (the CLI posts them
# before a conversation's first stream and again when it resumes one).
_announced: dict[str, None] = {}


async def _announce_trajectory(client: httpx.AsyncClient, token: str, trajectory_id: str) -> None:
    if trajectory_id in _announced:
        return
    _announced[trajectory_id] = None
    while len(_announced) > 4096:
        _announced.pop(next(iter(_announced)))
    try:
        resp = await _api_post(client, "v1internal:writeTrajectoryAcls", token, {"trajectoryId": trajectory_id})
        await http_pool.read_error_body(resp)
        await resp.aclose()
    except httpx.HTTPError:
        logger.debug("Antigravity writeTrajectoryAcls failed", exc_info=True)


async def complete_login(raw_input: str, verifier: str, expected_state: str, donated_by: int, *,
                         pending: dict | None = None) -> tuple[int | None, str]:
    code, state = parse_callback_input(raw_input)
    if not code:
        return None, "Paste the authorization code or the full redirect URL from Google."
    if state and expected_state and not hmac.compare_digest(state, expected_state):
        return None, "The state parameter did not match this sign-in attempt. Start again."
    try:
        tokens = await exchange_code(code, verifier)
    except ValueError as exc:
        return None, str(exc) or "Could not exchange the authorization code with Google."
    except httpx.HTTPError:
        return None, "Could not reach Google. Try again shortly."

    access = tokens["access_token"]
    userinfo = await fetch_userinfo(access)
    try:
        status, lca = await load_code_assist(access)
    except httpx.HTTPError:
        return None, "Could not reach Google Cloud Code Assist. Try again shortly."
    if status >= 400:
        msg = _error_message(lca) or f"HTTP {status}"
        return None, f"Google rejected Antigravity sign-in: {msg}"

    lca_info, err = _extract_load_info(lca)
    if err:
        return None, err

    profile = {
        "email": str(userinfo.get("email") or "").strip(),
        "account_id": str(userinfo.get("id") or userinfo.get("sub") or userinfo.get("email") or "").strip(),
        **lca_info,
    }
    if pending is not None and not logins.claim(donated_by, "antigravity", pending):
        return None, "That Antigravity sign-in expired, was cancelled or was replaced."
    sid = ensure_antigravity_source()
    cred_id = store_tokens(sid, tokens, donated_by=donated_by, label=profile["email"] or "Antigravity account", profile=profile)
    # The CLI starts right after its sign-in: its start burst reads the quota too.
    await _session_start(cred_id, access, str(lca_info.get("project_id") or ""))
    return cred_id, ""


def _parse_quota_summary(data: dict) -> list[dict]:
    if not isinstance(data, dict):
        return []
    buckets: list[dict] = []
    for item in data.get("buckets") or []:
        if isinstance(item, dict):
            buckets.append(item)
    for grp in data.get("groups") or []:
        if isinstance(grp, dict):
            # Each group is its own quota pool (Gemini; Claude and GPT models)
            # with its own 5-hour and weekly window, so the group names the label.
            gname = str(grp.get("displayName") or grp.get("display_name") or "").strip()
            for item in grp.get("buckets") or []:
                if isinstance(item, dict):
                    b = dict(item)
                    b["_group"] = gname
                    buckets.append(b)
    windows: list[dict] = []
    for b in buckets:
        if b.get("disabled"):
            continue
        rem = b.get("remainingFraction")
        if rem is None:
            rem = b.get("remaining_fraction")
        amount = b.get("remainingAmount", b.get("remaining_amount"))
        if rem is None and amount is None:
            continue
        try:
            frac = None if rem is None else max(0.0, min(1.0, float(rem)))
            left = None if amount is None else int(amount)
        except (TypeError, ValueError):
            continue
        # A bucket reports the share left (remainingFraction) or a count left
        # (remainingAmount, e.g. credits); a count has no limit to measure
        # against, so only an empty one has a percentage.
        if frac is not None:
            pct = round((1.0 - frac) * 100.0, 1)
        else:
            pct = 100.0 if left <= 0 else None
        window = str(b.get("window") or "").strip().lower()
        span = {"5h": "5-hour", "weekly": "Weekly"}.get(window, window or "Quota")
        group = str(b.get("_group") or "").strip()
        group = {"Gemini Models": "Gemini", "Claude and GPT models": "Claude & GPT"}.get(group, group)
        label = f"{group} {span}" if group else (b.get("displayName") or b.get("display_name") or span)
        reset = str(b.get("resetTime") or b.get("reset_time") or "").strip()
        win = {"id": str(b.get("bucketId") or b.get("bucket_id") or label), "label": label, "group": group,
               "window": window, "percent": pct, "resets_at": reset}
        if left is not None:
            win["remaining"] = left
        windows.append(win)
    windows.sort(key=lambda w: -1.0 if w["percent"] is None else w["percent"], reverse=True)
    return windows


async def refresh_quota(cred, *, force: bool = False) -> dict | None:
    return await shield_refresh(_refresh_quota(cred, force=force))


async def _refresh_quota(cred, *, force: bool) -> dict | None:
    async with _refresh_lock(int(cred["id"])):
        row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred["id"],))
        if not row or row["disabled"]:
            return None
        extra = accounts.cred_extra(row)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        if not force and creds.usage_fresh(billing, USAGE_TTL):
            return billing
        if extra.get("refresh_token"):
            when = _parse_ts(str(extra.get("expires_at") or ""))
            if not when or when <= datetime.now(timezone.utc) + REFRESH_WINDOW:
                if await _refresh_one_unlocked(row):
                    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred["id"],))
                    if not row or row["disabled"]:
                        return None
                    extra = accounts.cred_extra(row)

        token = _bearer(row, extra)
        if not token:
            return None
        tier = {"project_id": str(extra.get("project_id") or billing.get("project_id") or "").strip(),
                "plan_type": str(extra.get("plan_type") or billing.get("plan_type") or "Antigravity").strip(),
                "tier_id": str(extra.get("tier_id") or billing.get("tier_id") or "").strip(),
                "tier_checked_at": str(billing.get("tier_checked_at") or "")}
        # Consumer accounts have no per-user project: loadCodeAssist names the one
        # they share, so it is read once at link time and falls back to that.
        read_tier = not tier["tier_id"]
        if read_tier:
            await _read_tier(token, tier)
        project_id = tier["project_id"] = tier["project_id"] or CONSUMER_PROJECT

        windows: list[dict] = []
        last_error = ""
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                resp = await _api_post(client, QUOTA_PATH, token, {"project": project_id})
                if resp.status_code == 200:
                    windows = _parse_quota_summary(resp.json())
                elif resp.status_code == 429:
                    last_error = "rate limited"
                else:
                    last_error = f"HTTP {resp.status_code}"
        except Exception as exc:
            last_error = type(exc).__name__
        if not read_tier and windows and (_tier_due(tier["tier_checked_at"]) or _use_fell(billing.get("windows"), windows)):
            await _read_tier(token, tier)
        return _save_quota(row, windows, last_error, **tier)


# Google's tier is read again this often, and as soon as a window's use falls
# before its reset (an upgrade's larger limit), so a plan change reaches /plans.
TIER_TTL = 6 * 3600


async def _read_tier(token: str, tier: dict) -> None:
    try:
        status, data = await load_code_assist(token)
    except httpx.HTTPError:
        return
    info, _ = _extract_load_info(data) if status == 200 else ({}, "")
    if info:
        tier["project_id"] = info["project_id"]
        name = info["plan_type"]
        if info["tier_id"] or name != "Antigravity":
            # A name-only reply can change plans, but cannot tell the two Ultras apart.
            if info["tier_id"] or name.casefold() != tier["plan_type"].casefold():
                tier["tier_id"] = info["tier_id"]
            tier.update(plan_type=name, tier_checked_at=db.now())


def _tier_due(checked_at: str) -> bool:
    when = _parse_ts(checked_at)
    return not when or when <= datetime.now(timezone.utc) - timedelta(seconds=TIER_TTL)


def _use_fell(old, new: list[dict]) -> bool:
    """A window whose use fell while its reset time stayed: a reset card or an upgrade."""
    before = {(w.get("id"), w.get("resets_at")): w.get("percent") for w in old or [] if isinstance(w, dict)}
    return any(w["percent"] is not None and (before.get((w["id"], w["resets_at"])) or 0) - w["percent"] > 2 for w in new)


# Quota is read only around a turn, so an idle account keeps its last read.
# One at 100% gets no turns, and Google resets quotas before their stated
# reset time: a read with a spent window, or one whose reset time has passed,
# is read again this often until it is not.
STALE_QUOTA_TTL = 15 * 60


def _quota_stale(row) -> bool:
    try:
        billing = accounts.cred_extra(row).get("billing")
    except Exception:
        return False
    if not isinstance(billing, dict) or creds.usage_fresh(billing, STALE_QUOTA_TTL):
        return False
    now = datetime.now(timezone.utc)
    for win in billing.get("windows") or []:
        if not isinstance(win, dict):
            continue
        reset = _parse_ts(str(win.get("resets_at") or ""))
        if (win.get("percent") or 0) >= 100 or (reset and reset <= now):
            return True
    return False


async def refresh_stale_quotas() -> None:
    """Background job: reread the quota of accounts whose read is spent or past its reset."""
    rows = await asyncio.to_thread(
        db.fetchall,
        "SELECT c.* FROM credentials c JOIN sources s ON s.id=c.source_id WHERE s.type='antigravity' AND c.disabled=0",
    )
    rows = await asyncio.to_thread(lambda: [r for r in rows if _quota_stale(r)])
    await pool_refresh.sweep("antigravity", rows, refresh_quota, "Antigravity quota refresh", ttl=STALE_QUOTA_TTL)


def _save_quota(row, windows: list[dict], last_error: str, *, plan_type: str = "", project_id: str = "", tier_id: str | None = None,
                tier_checked_at: str = "") -> dict:
    """Store one quota read on the account; a failed read keeps the last windows."""
    extra = accounts.cred_extra(row)
    billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
    plan_type = plan_type or str(extra.get("plan_type") or billing.get("plan_type") or "Antigravity")
    project_id = project_id or str(extra.get("project_id") or billing.get("project_id") or "") or CONSUMER_PROJECT
    if tier_id is None:
        tier_id = str(extra.get("tier_id") or billing.get("tier_id") or "")
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    effective_windows = windows if windows else list(billing.get("windows") or [])
    peak = max((w["percent"] for w in effective_windows if isinstance(w, dict) and w.get("percent") is not None), default=None)
    merged = {
        **billing,
        "plan_type": plan_type,
        "tier_id": tier_id,
        "tier_checked_at": tier_checked_at or billing.get("tier_checked_at") or "",
        "project_id": project_id,
        "windows": effective_windows,
        # A read that returned no buckets repeats the last ones: not a new reading (plan_usage).
        "windows_stale": not windows,
        "credit_usage_percent": peak,
        "resets_at": next((w["resets_at"] for w in effective_windows if isinstance(w, dict) and w.get("resets_at")), ""),
        "checked_at": now_iso,
        "fetched_at": now_iso if not last_error else billing.get("fetched_at") or "",
        "last_error": last_error,
    }
    return _store_billing(int(row["id"]), merged, plan_type=plan_type, project_id=project_id, tier_id=tier_id)


async def _refresh_one_unlocked(cred) -> bool:
    if not settings.oauth_refresh_enabled:
        return False
    if not settings.antigravity_client_secret:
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
        revoked_grant(row, extra, "antigravity", disable_credential)
        return False
    try:
        r = await _go_post(http_pool.client(30), settings.antigravity_token_url, {
            "client_id": settings.antigravity_client_id,
            "client_secret": settings.antigravity_client_secret,
            "refresh_token": rt,
            "grant_type": "refresh_token",
        })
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
            revoked_grant(row, extra, "antigravity", disable_credential, oauth_reason(r.status_code, data))
        else:
            note_failure(row["id"], cooldown_seconds=60 if r.status_code == 429 else 30)
        return False
    new_rt = data["refresh_token"] if isinstance(data.get("refresh_token"), str) and data["refresh_token"] else rt
    extra["access_token"] = data["access_token"]
    extra["refresh_token"] = new_rt
    extra["expires_at"] = _expires_at(data.get("expires_in"))
    extra["auth_kind"] = "oauth"
    if data.get("scope"):
        extra["scope"] = str(data["scope"])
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


def _due_accounts(rows) -> tuple[list, list, list[float]]:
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
    if rows is not None:
        if not pool_refresh.scan_due("antigravity", rows):
            return False
        due, urgent, due_at = await asyncio.to_thread(_due_accounts, rows)
        pool_refresh.scanned("antigravity", rows, due_at)
        return await pool_refresh.refresh_tokens("antigravity", due, urgent, refresh_one, "Antigravity OAuth refresh")
    rows = await asyncio.to_thread(
        db.fetchall,
        "SELECT c.* FROM credentials c JOIN sources s ON s.id=c.source_id WHERE s.type='antigravity' AND c.disabled=0",
    )
    due, _urgent, due_at = await asyncio.to_thread(_due_accounts, rows)
    pool_refresh.scanned("antigravity", rows, due_at)
    if due:
        await pool_refresh.each(due, refresh_one, "Antigravity OAuth refresh", limit=pool_refresh.TOKEN_CONCURRENCY)
    return bool(due)


async def revoke_remote(cred) -> None:
    if not settings.oauth_refresh_enabled:
        return
    extra = accounts.cred_extra(cred)
    token = str(extra.get("refresh_token") or _bearer(cred, extra)).strip()
    if not token:
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            await _go_post(client, settings.antigravity_revoke_url, {"token": token})
    except Exception:
        logger.debug("Antigravity remote revoke failed", exc_info=True)


def antigravity_own_access(user_id: int) -> dict:
    return creds.own_access(ensure_antigravity_source(), user_id, credential_is_authed)


def _antigravity_live(row) -> bool:
    return creds.live_row(row, credential_is_authed)


def antigravity_access_state(user_id: int) -> dict:
    return pool_policy.with_open_access(user_id, "antigravity", antigravity_own_access(user_id), _antigravity_live)


def user_has_antigravity(user_id: int) -> bool:
    return bool(antigravity_access_state(user_id)["ok"])


# An open session's heartbeat re-reads the catalog every HEARTBEAT_TICKS
# minutes; a list older than this means no session is open.
CATALOG_FRESH = 2 * HEARTBEAT_TICKS * 60.0


async def fetch_catalog() -> list[str]:
    # The CLI reads the catalog as it starts and on its heartbeat, which keep
    # the cache current while a session is open; an idle pool reads it itself.
    if catalog_read(CATALOG_FRESH) and not catalog_forced.get():
        return cached_models()
    sid = ensure_antigravity_source()
    rows = await asyncio.to_thread(
        db.fetchall,
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (sid,),
    )
    for cred in rows:
        extra = accounts.cred_extra(cred)
        if not credential_is_authed(cred, extra):
            continue
        token = _bearer(cred, extra)
        project_id = str(extra.get("project_id") or "").strip()
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                # The CLI's fetchAvailableModels always names the project.
                resp = await _api_post(client, "v1internal:fetchAvailableModels", token, {"project": project_id or CONSUMER_PROJECT})
            if resp.status_code == 200:
                parsed = parse_available_models(resp.json())
                if parsed:
                    return _remember_models(parsed)
        except Exception:
            logger.debug("Antigravity fetchAvailableModels failed", exc_info=True)
    return cached_models()


def _is_tos_block(status: int, body) -> bool:
    if status != 403:
        return False
    msg = _error_message(body).lower()
    if "terms of service" in msg or "account is blocked" in msg or "suspended" in msg:
        return True
    err = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else {}
    for item in err.get("details") if isinstance(err.get("details"), list) else []:
        if isinstance(item, dict):
            reason = str(item.get("reason") or "").strip().upper()
            if reason in _TOS_REASONS or "TOS" in reason or "SUSPEND" in reason:
                return True
    return False


class AntigravitySource:
    type_id = "antigravity"

    def __init__(self, row, cfg: dict, credentials: list):
        self.source_id = int(row["id"])
        self.name = row["name"]
        self.cfg = cfg
        self.creds = credentials

    def _pick(
        self,
        exclude: set[int] | None = None,
        prefer_id: int | None = None,
        owner_id: int | None = None,
        hint_id: int | None = None,
        primary_id: int | None = None,
        why: list | None = None,
    ):
        now = datetime.now(timezone.utc)
        return pick_account(
            self.creds,
            kind="antigravity",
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
        return names or list(ANTIGRAVITY_MODELS)

    async def _post(self, client: httpx.AsyncClient, token: str, payload: dict):
        return await _stream_post(client, token, payload)

    async def chat(
        self,
        body: dict,
        *,
        session_id: str | None = None,
        user_id: int | None = None,
        affinity_id: str | None = None,
    ) -> ChatResult:
        rows = await pool_refresh.pool_rows(self.source_id, refresh_due)
        with db.read_memo():
            self.creds = await asyncio.to_thread(pool_policy.filter_credentials, rows, "antigravity", user_id)
            tried: set[int] = set()
            attempts: list[dict] = []
            last = ChatResult(status=503, body={"error": {"message": "No Antigravity accounts in the pool"}})
            requested = str(body.get("model") or ANTIGRAVITY_MODELS[0])
            upstream = upstream_id(requested)
            public_id = fuse_id(upstream)
            want_stream = bool(body.get("stream"))
            prefer_id, hint_id, primary_id = await asyncio.to_thread(
                pool_refresh.pins, "antigravity", session_id, affinity_id, user_id
            )
        failover = Failover()
        why: list = []
        titled = False

        while True:
            picked = self._pick(
                exclude=tried,
                prefer_id=prefer_id,
                owner_id=user_id,
                hint_id=hint_id,
                primary_id=primary_id,
                why=why,
            )
            if not picked:
                if not tried:
                    last = explain_empty("antigravity", why, user_id=user_id)
                if attempts and last.credential_id == attempts[-1].get("credential_id"):
                    attempts.pop()
                last.attempts = attempts
                return last

            cred, extra = picked
            cid = int(cred["id"])
            tried.add(cid)
            pool_refresh.note_invoke(note_pool_invoke, cid)
            token = _bearer(cred, extra)
            client = http_pool.client(httpx.Timeout(300.0, connect=15.0))
            resp = None
            stream_reserved = False
            try:
                reserve(cid)
                req_body = pool_policy.lent_payload(body, cred, user_id)
                project_id = str(extra.get("project_id") or "").strip()
                # One chat keeps the CLI's per-conversation ids; where the request
                # sits in the trajectory (every user message, answer and tool step
                # counts) is read off the messages, and a continued conversation
                # names its previous user turn's execution.
                _, requests_before, turns = trajectory_steps(req_body)
                payload = build_generate_payload(
                    req_body, upstream, project_id=project_id,
                    conversation=new_conversation(session_id, turn=turns - 2 if turns > 1 else None),
                )
                await _session_start(cid, token, project_id)
                await _announce_trajectory(client, token, str(payload["request"]["labels"]["trajectory_id"]))
                if not titled and requests_before == 0 and turns == 1:
                    # A conversation's first model request goes out beside agy's title request.
                    titled = True
                    title = build_title_payload(req_body, project_id=payload["project"], session_id=payload["request"]["sessionId"])
                    if title:
                        _spawn(_title_request(token, title))
                resp = await self._post(client, token, payload)
                status = resp.status_code

                if status == 401 and extra.get("refresh_token"):
                    await http_pool.read_error_body(resp)
                    await resp.aclose()
                    ok = await refresh_one(cred)
                    if ok:
                        attempts.append({"credential_id": cid, "status": 401, "usage": {}})
                        row = await asyncio.to_thread(db.fetchone, "SELECT * FROM credentials WHERE id=?", (cid,))
                        if row is None:
                            continue
                        extra = accounts.cred_extra(row)
                        token = _bearer(row, extra)
                        resp = await self._post(client, token, payload)
                        status = resp.status_code

                if status >= 400:
                    raw_bytes = await http_pool.read_error_body(resp)
                    raw_text = raw_bytes.decode("utf-8", errors="replace")
                    retry_after = str(resp.headers.get("retry-after") or "").strip()
                    resp_headers = provider_errors.keep_headers(getattr(resp, "headers", None))
                    await resp.aclose()
                    try:
                        parsed_err = json.loads(raw_text)
                    except Exception:
                        parsed_err = None
                    if isinstance(parsed_err, dict) and isinstance(parsed_err.get("error"), dict):
                        err_obj = dict(parsed_err["error"])
                    else:
                        err_obj = {"message": f"Antigravity request failed ({status})" + (f": {raw_text[:300]}" if raw_text else "")}
                    last = ChatResult(
                        status=status,
                        body={"error": err_obj, "_fuse_headers": resp_headers},
                        credential_id=cid,
                        model=public_id,
                        response_headers={"Retry-After": retry_after} if retry_after else {},
                    )
                    if status == 401:
                        if auth_failure_confirmed(cid):
                            disable_credential(cid, extra=cred.get("extra"))
                        last.status = 502
                        detail = _error_message(parsed_err) or raw_text[:300]
                        last.body = {"error": {"message": "Antigravity rejected the configured account" + (f": {detail}" if detail else "")}}
                        attempts.append({"credential_id": cid, "status": status, "usage": {}})
                        last.attempts = attempts
                        continue
                    if _is_tos_block(status, parsed_err or last.body):
                        disable_credential(cid, extra=cred.get("extra"))
                        last.attempts = attempts
                        return last
                    if status == 429 or (status in (500, 502, 503, 529) and failover.server_error(cid, status, 15)):
                        if status == 429:
                            info = provider_errors.classify("antigravity", status, last.body)
                            note_failure(cid, cooldown_seconds=provider_errors.cooldown(info, 60), limit=True)
                        attempts.append({"credential_id": cid, "status": status, "usage": {}})
                        last.attempts = attempts
                        continue
                    last.attempts = attempts
                    return last

                reply: dict = {}
                if want_stream:
                    collected: dict = {}
                    stream = UsageStream(
                        _translated_stream(resp, upstream, collected, reply, public_id=public_id),
                        collected,
                        cleanup=(resp.aclose,),
                    )
                    stream_reserved = True
                    failover.served()
                    return self._stream_result(stream, collected, reply, cred, session_id, public_id, attempts)

                try:
                    agg_status, agg_body, agg_usage = await _aggregate(resp, upstream, reply, public_id=public_id)
                finally:
                    await resp.aclose()
                if agg_status != 200:
                    # Even a malformed or truncated 200 may have generated on this account.
                    return ChatResult(status=agg_status, body=agg_body, usage=interrupted_usage(agg_usage),
                                      credential_id=cid, model=public_id, attempts=attempts)
                failover.served()
                await asyncio.to_thread(bind, "antigravity", session_id, cid)
                _turn_done(cid, reply)
                last = ChatResult(status=200, body=agg_body, usage=agg_usage, credential_id=cid, model=public_id)
                last.attempts = attempts
                return last
            except UnsupportedInput as exc:
                return exc.result(public_id)
            except httpx.HTTPError as exc:
                failed = 504 if isinstance(exc, httpx.TimeoutException) else 502
                phase = "response_received" if resp is not None and resp.status_code == 200 else transport_phase(exc)
                if resp is not None:
                    try:
                        await resp.aclose()
                    except Exception:
                        pass
                last = ChatResult(status=failed, body={"error": {"message": f"Antigravity request failed ({type(exc).__name__})"}},
                                  usage={"failure_phase": phase}, credential_id=cid, model=public_id, attempts=attempts)
                if phase == "pre_generation" and failover.server_error(cid, failed, 15, phase=phase):
                    attempts.append({"credential_id": cid, "status": failed, "usage": last.usage})
                    continue
                return last
            finally:
                if not stream_reserved:
                    release(cid)

    def _stream_result(self, stream, collected: dict, reply: dict, cred, session_id: str | None, model: str, attempts: list[dict]) -> ChatResult:
        cid = int(cred["id"])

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
                    await asyncio.to_thread(bind, "antigravity", session_id, cid)
                    _turn_done(cid, reply)
                elif status == "failed":
                    note_failure(cid, cooldown_seconds=5, affinity_safe=True)

        wrapped = UsageStream(_bind_on_finish(), collected, on_close=lambda: release(cid), cleanup=(stream.aclose,))
        result = ChatResult(status=200, stream=wrapped, credential_id=cid, model=model)
        result.attempts = attempts
        return result
