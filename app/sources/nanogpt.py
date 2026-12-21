"""NanoGPT pool.

Sign-in is NanoGPT's OAuth PKCE key handoff (browser to `/auth`, back to
Fuse's callback, code exchanged at `POST /api/v1/auth/keys`), its CLI device
login, or a pasted `sk-nano-` key. Every path yields a long-lived API key:
there is no refresh token and no revoke endpoint.

Two lanes. A subscription-included model may run on another user's shared
key only when that key cannot reach its owner's balance (billing mode
"Subscription only" or a $0 cap): NanoGPT bills a "subscription first" key's
balance once quota runs out, and provider pins, cache markers or billing_mode
switch a request to pay-as-you-go. Paid models, and keys that can spend
balance, serve only their owner.

Chat, catalog and quota use the direct API host; sign-in uses the website.
Probes read usage and the catalog only, never a completion.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
import secrets
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode, urlparse

import httpx

from ..providers.spec import CATALOG_TTL, catalog_forced
from ..providers import creds, routing
from .. import accounts, db, file_images
from ..config import settings
from ..crypto import DecryptionError, encrypt
from ..providers.reasoning import fill_reasoning
from ..proxy import UsageStream, openai_chat
from . import http_pool, pool_policy, pool_refresh
from .base import EFFORTS, ChatResult, map_effort
from .grok import apply_usage_guard, is_held
from .pool_pick import Failover, auth_failure_confirmed, explain_empty, note_failure, pick_account, release, reserve
from .pool_session import bind, drop_cache_routing_fields

PUBLIC_PREFIX = "nanogpt/"
SCOPE = "api.use models.read"
USAGE_TTL = 300
PROVIDERS_TTL = 3600.0
MAX_PAID_MODELS = 500
MAX_PINNED_MODELS = 200
MAX_PINS = 50
# Chat Completions fields a request on someone else's key may carry. Anything
# else (provider, billing_mode, prompt_caching, cache_control, caching,
# web_search, memory, advisor, service_tier, …) can move it to pay-as-you-go
# on the donor's balance or add paid extras, and n spends the donor's quota
# once per choice.
_BORROWED_FIELDS = frozenset(
    {
        "model", "messages", "stream", "stream_options", "temperature", "top_p", "top_k", "min_p",
        "max_tokens", "max_completion_tokens", "stop", "seed", "presence_penalty",
        "frequency_penalty", "repetition_penalty", "logit_bias", "logprobs", "top_logprobs",
        "response_format", "tools", "tool_choice", "parallel_tool_calls", "user", "reasoning_effort",
    }
)
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

_catalog: tuple[float, dict] | None = None
_catalog_ok = False
_providers: dict[str, tuple[float, list[dict]]] = {}
_refresh_locks: dict[int, asyncio.Lock] = {}


def _web() -> str:
    return settings.nanogpt_web_base.rstrip("/")


def _api() -> str:
    return settings.nanogpt_api_base.rstrip("/")


def _headers(key: str) -> dict:
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json", "Accept": "application/json"}


_as_float = creds.as_float


_as_int = creds.positive_int


def ensure_nanogpt_source() -> int:
    from . import _ensure_typed_source

    return _ensure_typed_source("nanogpt", "NanoGPT", {})


# --- Model ids and catalog ---------------------------------------------------

def public_id(upstream: str) -> str:
    return PUBLIC_PREFIX + upstream


def upstream_id(model: str) -> str:
    mid = (model or "").strip()
    return mid[len(PUBLIC_PREFIX):] if mid.startswith(PUBLIC_PREFIX) else mid


def is_nanogpt_model(model: str) -> bool:
    return (model or "").startswith(PUBLIC_PREFIX)


def parse_catalog(payload) -> dict:
    """Text models from `GET /v1/models?detailed=true`, keyed by NanoGPT id."""
    by_id: dict[str, dict] = {}
    for item in (payload.get("data") if isinstance(payload, dict) else None) or []:
        if not isinstance(item, dict):
            continue
        mid = item.get("id")
        if not isinstance(mid, str) or not mid.strip() or len(mid) > 200 or any(ord(ch) < 33 for ch in mid):
            continue
        arch = item.get("architecture") if isinstance(item.get("architecture"), dict) else {}
        outputs = arch.get("output_modalities")
        if isinstance(outputs, list) and "text" not in outputs:
            continue
        caps = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
        sub = item.get("subscription") if isinstance(item.get("subscription"), dict) else {}
        efforts = item.get("reasoning_efforts")
        by_id[mid] = {
            "name": str(item.get("name") or mid)[:120],
            "subscription": sub.get("included") is True,
            "reasoning_efforts": [e for e in EFFORTS if isinstance(efforts, list) and e in efforts],
            "image": caps["vision"] if isinstance(caps.get("vision"), bool) else None,
            "context_length": _as_int(item.get("context_length")),
            "max_output_tokens": _as_int(item.get("max_output_tokens")),
            "pricing": item.get("pricing") if isinstance(item.get("pricing"), dict) else {},
        }
    return {"by_id": by_id}


async def _subscription_ids(client: httpx.AsyncClient) -> set[str] | None:
    """`GET /subscription/v1/models`, the documented list of subscription-
    included models; None when it cannot be read."""
    try:
        r = await client.get(_api() + "/subscription/v1/models")
        r.raise_for_status()
        data = r.json()
    except (httpx.HTTPError, ValueError):
        return None
    items = data.get("data") if isinstance(data, dict) else None
    ids = {m["id"] for m in items or [] if isinstance(m, dict) and isinstance(m.get("id"), str)}
    return ids or None


async def fetch_catalog(*, force: bool = False) -> dict:
    """The public text catalog. The same for every key, so one shared copy."""
    global _catalog, _catalog_ok
    if not force and _catalog and time.time() - _catalog[0] < CATALOG_TTL:
        return _catalog[1]
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(_api() + "/v1/models", params={"detailed": "true"})
            r.raise_for_status()
            catalog = parse_catalog(r.json())
            # The detailed catalog's `subscription.included` is undocumented;
            # the subscription list is the documented source, the field the fallback.
            subscription = await _subscription_ids(client) if catalog["by_id"] else None
            for mid, rec in catalog["by_id"].items() if subscription else ():
                rec["subscription"] = mid in subscription
    except (httpx.HTTPError, ValueError):
        catalog = {"by_id": {}}
    if not catalog["by_id"]:
        _catalog_ok = False
        return _catalog[1] if _catalog else catalog
    _catalog = (time.time(), catalog)
    _catalog_ok = True
    _persist(catalog, _catalog[0])
    return catalog


def _persist(catalog: dict, at: float) -> None:
    from ..providers import catalogs

    try:
        catalogs.save_detail(ensure_nanogpt_source(), "nanogpt", catalog, at)
    except Exception:
        pass  # the in-memory catalog serves; the next fetch stores it


def load_saved() -> None:
    """At boot: the stored catalog, so the first pages need no fetch."""
    global _catalog, _catalog_ok
    from ..providers import catalogs

    if _catalog is None:
        stored = catalogs.load_detail(ensure_nanogpt_source())
        if stored and stored[1].get("by_id"):
            _catalog, _catalog_ok = stored, True


def cached_catalog() -> dict | None:
    return _catalog[1] if _catalog else None


def catalog_available() -> bool:
    return _catalog_ok


def catalog_record(model: str) -> dict | None:
    """The record of a Fuse id or of an upstream id. Some upstream ids start
    with the Fuse prefix themselves (nanogpt/coding-router)."""
    by_id = (cached_catalog() or {}).get("by_id") or {}
    return by_id.get(model) or by_id.get(upstream_id(model))


async def refresh_due() -> None:
    """Refresh-loop job: re-read the catalog once it ages past CATALOG_TTL."""
    if _catalog and time.time() - _catalog[0] < CATALOG_TTL:
        return
    await fetch_catalog(force=True)


def efforts_for(model: str | None) -> tuple[str, ...]:
    rec = catalog_record(model or "") or {}
    return tuple(rec.get("reasoning_efforts") or ())


# --- Per-user model list ------------------------------------------------------
#
# Which models a user shows lives in app/providers/model_prefs.py (groups
# "subscription", on by default, and "paid", off). Pins and provider order
# live in users.pool_prefs["nanogpt"]["provider_prefs"], apart from lending.

def _provider_prefs(item) -> dict:
    if not isinstance(item, dict):
        return {}
    raw = item.get("provider_prefs", item.get("models"))  # legacy routing dict, never the lending list
    return raw if isinstance(raw, dict) else {}


def model_prefs(user_id: int | None) -> dict:
    from ..providers import model_prefs as mprefs

    raw = _provider_prefs(pool_policy.user_prefs(int(user_id)).get("nanogpt")) if user_id else {}
    pins = raw.get("providers") if isinstance(raw.get("providers"), dict) else {}
    steer = raw.get("routing") if isinstance(raw.get("routing"), dict) else {}
    prefs = mprefs.load(user_id, "nanogpt")
    return {
        "subscription": mprefs.group_on("nanogpt", "subscription", prefs),
        "paid_all": mprefs.group_on("nanogpt", "paid", prefs),
        "paid": [upstream_id(m) for m, on in prefs["models"].items()
                 if on and mprefs.group_of("nanogpt", m) == "paid"][:MAX_PAID_MODELS],
        "providers": {
            str(mid): [s for s in slugs if isinstance(s, str) and s][:MAX_PINS]
            for mid, slugs in pins.items()
            if isinstance(slugs, list) and slugs
        },
        # Provider order and precision floor: applied only to requests that
        # bill pay-as-you-go anyway (chat_payload), never to plan-covered ones.
        "routing": {
            "sort": routing.clean_sort(steer.get("sort")),
            "min_precision": routing.clean_floor(steer.get("min_precision")),
            "precision_unknown": steer.get("precision_unknown") is not False,
        },
    }


def _save_pins(user_id: int, pins: dict) -> None:
    _save_models_field(user_id, "providers", pins)


def set_routing(user_id: int, *, sort: str | None = None, floor: str | None | bool = False,
                allow_unknown: bool | None = None) -> dict:
    """Change any of the provider order, the precision floor (None: any) and
    whether unpublished precision passes it; floor=False leaves it."""
    steer = dict(model_prefs(user_id)["routing"])
    if sort is not None:
        steer["sort"] = routing.clean_sort(sort)
    if floor is not False:
        steer["min_precision"] = routing.clean_floor(floor)
    if allow_unknown is not None:
        steer["precision_unknown"] = bool(allow_unknown)
    _save_models_field(user_id, "routing", steer)
    return steer


def _save_models_field(user_id: int, field: str, value) -> None:
    uid = int(user_id)
    with db.tx() as conn:
        row = conn.execute("SELECT pool_prefs FROM users WHERE id=? FOR UPDATE", (uid,)).fetchone()
        try:
            data = json.loads((row["pool_prefs"] if row else None) or "{}")
        except (json.JSONDecodeError, TypeError):
            data = {}
        data = data if isinstance(data, dict) else {}
        item = dict(data.get("nanogpt")) if isinstance(data.get("nanogpt"), dict) else {}
        item["provider_prefs"] = {**_provider_prefs(item), field: value}
        data["nanogpt"] = item
        conn.execute("UPDATE users SET pool_prefs=? WHERE id=?", (json.dumps(data), uid))


def set_model_switches(user_id: int, *, subscription: bool | None = None, paid_all: bool | None = None) -> dict:
    from ..providers import model_prefs as mprefs

    if subscription is not None:
        mprefs.set_group(user_id, "nanogpt", "subscription", bool(subscription))
    if paid_all is not None:
        mprefs.set_group(user_id, "nanogpt", "paid", bool(paid_all))
    return model_prefs(user_id)


def set_paid_model(user_id: int, upstream: str, on: bool) -> bool:
    from ..providers import model_prefs as mprefs

    try:
        mprefs.set_model(user_id, "nanogpt", public_id(upstream), bool(on))
    except ValueError:
        return False
    return True


def set_model_providers(user_id: int, upstream: str, slugs: list[str]) -> bool:
    """Empty slugs restores NanoGPT's own routing for that model."""
    pins = model_prefs(user_id)["providers"]
    clean = list(dict.fromkeys(s.strip()[:64] for s in slugs if isinstance(s, str) and s.strip()))[:MAX_PINS]
    if clean:
        if upstream not in pins and len(pins) >= MAX_PINNED_MODELS:
            return False
        pins[upstream] = clean
    else:
        pins.pop(upstream, None)
    _save_pins(user_id, pins)
    return True


# --- Credentials, access and lanes ------------------------------------------

def _billing(extra: dict | None) -> dict:
    extra = extra if isinstance(extra, dict) else {}
    return extra.get("billing") if isinstance(extra.get("billing"), dict) else {}


def billing_has_subscription(billing: dict | None) -> bool:
    return isinstance(billing, dict) and billing.get("active") is True


def shareable(extra: dict | None) -> bool:
    """An active subscription on a key that cannot spend its owner's balance,
    per a reading whose refresh did not fail. A failed refresh keeps the last
    reading, which may predate the owner allowing balance spend."""
    billing = _billing(extra)
    if billing.get("last_error"):
        return False
    return billing_has_subscription(billing) and billing.get("allows_balance") is False


def reading_recent(extra: dict | None) -> bool:
    """The last successful usage reading is under two refresh periods old."""
    when = _parse_ts(_billing(extra).get("fetched_at") or "")
    return bool(when and datetime.now(timezone.utc) - when < timedelta(seconds=2 * USAGE_TTL))


def _stale_loan(row, uid: int | None) -> bool:
    """Another user's key whose last reading is too old to lend it on."""
    try:
        return pool_policy.donated_by(row) != uid and not reading_recent(accounts.cred_extra(row))
    except (DecryptionError, accounts.CredentialDataError):
        return False


def lendable_row(row) -> bool:
    try:
        return shareable(accounts.cred_extra(row))
    except (DecryptionError, accounts.CredentialDataError):
        return False


def credential_is_authed(cred, extra: dict | None = None) -> bool:
    try:
        if cred["disabled"]:
            return False
    except (KeyError, IndexError, TypeError):
        return False
    err = str(_billing(extra if extra is not None else accounts.cred_extra(cred)).get("last_error") or "")
    return "401" not in err and "403" not in err


disable_credential = creds.disable_credential


def nanogpt_own_access(user_id: int) -> dict:
    return creds.own_access(ensure_nanogpt_source(), user_id, credential_is_authed, skip_unreadable=True)


def _nanogpt_live(row) -> bool:
    if is_held(row):
        return False
    extra = accounts.cred_extra(row)
    return credential_is_authed(row, extra) and shareable(extra)


def lends_any(user_id: int) -> bool:
    """One of this user's keys is authed and lendable to others."""
    sid = ensure_nanogpt_source()
    rows = db.fetchall_memo(
        "SELECT * FROM credentials WHERE source_id=? AND donated_by=? AND disabled=0", (sid, user_id)
    )
    for row in rows:
        try:
            extra = accounts.cred_extra(row)
        except (DecryptionError, accounts.CredentialDataError):
            continue
        if credential_is_authed(row, extra) and shareable(extra):
            return True
    return False


def nanogpt_access_state(user_id: int) -> dict:
    return pool_policy.with_open_access(user_id, "nanogpt", nanogpt_own_access(user_id), _nanogpt_live)


def user_has_nanogpt(user_id: int) -> bool:
    return nanogpt_access_state(user_id)["ok"]


note_pool_invoke = creds.note_pool_invoke


def listable_models(names: list[str], user_id: int | None) -> list[str]:
    """Subscription models, and paid ones only on the user's own key; then
    what the user turned on (app/providers/model_prefs.py)."""
    from ..providers import model_prefs as mprefs

    return mprefs.visible("nanogpt", user_id, lane_models(names, user_id))


def lane_models(names: list[str], user_id: int | None) -> list[str]:
    """What this user could run, before their own on/off choices."""
    if not user_id:
        return []
    by_id = (cached_catalog() or {}).get("by_id") or {}
    own = nanogpt_own_access(user_id)["ok"]
    return [name for name in names
            if (rec := by_id.get(upstream_id(name))) is not None and (rec["subscription"] or own)]


async def resolve(model: str, user_id: int | None) -> str | None:
    if not is_nanogpt_model(model):
        return None
    catalog = cached_catalog() or await fetch_catalog()
    upstream = upstream_id(model)
    if upstream not in catalog["by_id"]:
        return None
    return upstream if listable_models([model], user_id) else None


def denied_reason(model: str, user_id: int | None) -> str | None:
    rec = catalog_record(model) if is_nanogpt_model(model) else None
    if rec is None or not user_id:
        return None
    if not user_has_nanogpt(user_id):
        return "Connect a NanoGPT account to use NanoGPT models."
    from ..providers import model_prefs as mprefs

    if not rec["subscription"] and not nanogpt_own_access(user_id)["ok"]:
        return "Paid NanoGPT models run only on your own NanoGPT account. Sign in with NanoGPT on Sources."
    public = public_id(upstream_id(model))
    if mprefs.allowed("nanogpt", user_id, public):
        return None
    prefs = mprefs.load(user_id, "nanogpt")
    group = "subscription" if rec["subscription"] else "paid"
    if public not in prefs["models"] and not mprefs.group_on("nanogpt", group, prefs):
        if group == "subscription":
            return "NanoGPT subscription models are turned off for your account. Turn them on under Sources."
        return "That paid NanoGPT model is not enabled for your account. Turn it on under Sources."
    return "That NanoGPT model is turned off for your account. Turn it on under Sources."


# --- Sign-in ------------------------------------------------------------------

def redirect_ok(uri: str) -> bool:
    """NanoGPT accepts HTTPS callbacks, or loopback HTTP with an explicit port."""
    p = urlparse(uri or "")
    host = (p.hostname or "").lower()
    if not host or p.fragment or p.username or p.password:
        return False
    if p.scheme == "https":
        return True
    return p.scheme == "http" and host in ("127.0.0.1", "localhost", "::1") and p.port is not None


def start_login(redirect_uri: str) -> dict:
    """One PKCE round. The verifier stays server-side in the pending sign-in."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(24)
    params = {
        "callback_url": redirect_uri,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "scope": SCOPE,
        "state": state,
        "client_name": (settings.nanogpt_client_name or "Fuse")[:64],
    }
    invitation = (settings.nanogpt_invitation_code or "").strip()
    if invitation:
        params["invitation_code"] = invitation[:256]
    return {"kind": "oauth", "verifier": verifier, "state": state, "auth_url": f"{_web()}/auth?{urlencode(params)}"}


def key_shape(raw: str) -> str:
    """An inference key (`sk-nano-…` or a legacy UUID), else ''. Management
    tokens (`sk-nano-mgmt-`) cannot run models."""
    key = (raw or "").strip()
    if key.startswith("sk-nano-mgmt-"):
        return ""
    if key.startswith("sk-nano-") and 12 <= len(key) <= 200 and all(33 <= ord(ch) <= 126 for ch in key):
        return key
    return key if _UUID.match(key) else ""


async def exchange_code(code: str, verifier: str) -> tuple[str, str]:
    """(api key, NanoGPT user id). ValueError carries a user-facing message."""
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.post(
                _web() + "/api/v1/auth/keys",
                json={"grant_type": "authorization_code", "code": code, "code_verifier": verifier},
            )
    except httpx.HTTPError:
        raise ValueError("Could not reach NanoGPT. Try again.") from None
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code != 200 or not isinstance(data, dict):
        raise ValueError("NanoGPT did not accept that sign-in. Start again.")
    key = key_shape(str(data.get("key") or data.get("access_token") or ""))
    if not key:
        raise ValueError("NanoGPT returned no API key. Start again.")
    return key, str(data.get("user_id") or "")[:80]


async def start_device() -> dict:
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post(
            _web() + "/api/cli-login/start", json={"client_name": (settings.nanogpt_client_name or "Fuse")[:64]}
        )
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, dict) or not isinstance(data.get("device_code"), str) or not data["device_code"]:
        raise ValueError("invalid device login response")
    verify = data.get("verification_uri_complete") or data.get("verification_uri") or ""
    return {
        "kind": "device",
        "device_code": data["device_code"],
        "user_code": str(data.get("user_code") or "")[:32],
        "verify": str(verify),
        "interval": _as_int(data.get("interval")) or 3,
    }


async def poll_device(device_code: str) -> dict:
    """{"key": …}, {"pending": True}, or {"error": status}."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        r = await client.post(_web() + "/api/cli-login/poll", json={"device_code": device_code})
    try:
        data = r.json()
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    if r.status_code == 200 and data.get("status") == "approved":
        key = key_shape(str(data.get("key") or ""))
        return {"key": key} if key else {"error": "invalid key"}
    if r.status_code in (404, 409, 410):
        return {"error": str(data.get("status") or data.get("error") or r.status_code)}
    return {"pending": True}


_find_key = creds.find_key


def save_key(source_id: int, key: str, donated_by: int, *, label: str = "", auth_kind: str = "oauth", account_id: str = "") -> int:
    """NanoGPT hands the same key back for an unchanged grant, so a repeat
    sign-in re-enables the row it already has. An active key stays with its
    donor; another user signing into the same NanoGPT account never takes it."""
    existing = _find_key(source_id, key)
    if existing and not existing["disabled"] and int(existing["donated_by"] or 0) != int(donated_by):
        raise ValueError("pooled")
    extra = {"auth_kind": auth_kind, "account_id": account_id}
    name = (label or "").strip()[:80] or "NanoGPT account"
    if existing:
        db.execute(
            "UPDATE credentials SET disabled=0, donated_by=?, label=?, secret=?, extra=? WHERE id=?",
            (donated_by, name, encrypt(key), encrypt(json.dumps(extra)), existing["id"]),
        )
        return int(existing["id"])
    return accounts.add_credential(source_id, name, key, extra=extra, donated_by=donated_by)


# --- Usage --------------------------------------------------------------------

def _iso_ms(value) -> str:
    ms = _as_float(value)
    if ms is None or ms <= 0:
        return ""
    try:
        return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OverflowError, OSError, ValueError):
        return ""


def parse_usage(data: dict) -> dict:
    """`GET /subscription/v1/usage`. percentUsed is a fraction and may pass 1;
    a null counter (degraded) is no reading, never an empty quota."""
    windows = []
    for field, name in (("dailyInputTokens", "Daily"), ("weeklyInputTokens", "Weekly")):
        raw = data.get(field)
        pct = _as_float(raw.get("percentUsed")) if isinstance(raw, dict) else None
        if pct is not None:
            windows.append({"name": name, "percent": max(0.0, min(100.0, pct * 100.0)), "reset_at": _iso_ms(raw.get("resetAt"))})
    routing = data.get("routing") if isinstance(data.get("routing"), dict) else {}
    period = data.get("period") if isinstance(data.get("period"), dict) else {}
    weekly = next((w for w in windows if w["name"] == "Weekly"), None)
    active = data.get("active") is True
    allows = routing.get("paidSpendPolicyAllowsBalance")
    return {
        "active": active,
        "state": str(data.get("state") or "")[:16],
        "plan_type": "subscription" if active else "pay as you go",
        "period_type": weekly["name"] if weekly else (windows[0]["name"] if windows else ""),
        # The weekly reset names the period the off-site guard compares within.
        "period_start": weekly["reset_at"] if weekly else "",
        "period_end": (weekly or windows[0])["reset_at"] if windows else str(period.get("currentPeriodEnd") or "")[:40],
        "windows": windows,
        "products": [{"product": w["name"], "usage_percent": w["percent"]} for w in windows],
        "credit_usage_percent": max((w["percent"] for w in windows), default=None),
        "allows_balance": allows if isinstance(allows, bool) else None,
        "recommended": str(routing.get("recommendedMode") or "")[:16],
    }


async def _fetch_balance(client: httpx.AsyncClient, key: str) -> tuple[float | None, int]:
    """`POST /check-balance`: the account's USD balance, and the HTTP status."""
    try:
        b = await client.post(_api() + "/check-balance", headers={"x-api-key": key})
        body = b.json() if b.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None, 0
    return (_as_float(body.get("usd_balance")) if isinstance(body, dict) else None), b.status_code


async def fetch_usage(key: str) -> tuple[dict | None, str]:
    """Quota and routing advice, plus the USD balance. Never a completion.
    The balance is read on its own: an account without a subscription still
    has one, even when the usage endpoint has nothing to say about it."""
    client = http_pool.client(15.0)

    async def usage():
        try:
            r = await client.get(_api() + "/subscription/v1/usage", headers=_headers(key))
        except httpx.HTTPError:
            return None, "fetch failed"
        if r.status_code != 200:
            return None, f"http {r.status_code}"
        try:
            data = r.json()
        except ValueError:
            return None, "invalid JSON"
        return (data, "") if isinstance(data, dict) else (None, "invalid JSON")

    (data, err), (balance, balance_status) = await asyncio.gather(usage(), _fetch_balance(client, key))
    if data is None:
        if err in ("http 401", "http 403") or balance_status != 200 or balance is None:
            return None, err
        # A pay-as-you-go reading: no plan, only money.
        data = {}
    parsed = parse_usage(data)
    if not isinstance(data.get("active"), bool):
        # A balance alone can't confirm a cancellation for plan history.
        parsed["windows_stale"] = True
    if balance is not None and balance >= 0:
        parsed["prepaid_cents"] = int(round(balance * 100))
    return parsed, ""


_parse_ts = creds.parse_ts


def _usage_fresh(billing: dict) -> bool:
    return creds.usage_fresh(billing, USAGE_TTL)


def _store_billing(cred_id: int, parsed: dict, *, error: str = "") -> dict:
    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred_id,))
    if not row:
        return {}
    extra = accounts.cred_extra(row)
    billing = _billing(extra)
    now = db.now()
    billing["checked_at"] = now
    if error:
        billing["last_error"] = error[:200]
        extra["billing"] = billing
        accounts.update_extra(cred_id, extra)
        return billing
    # A fresh snapshot replaces the old one: a lapsed plan must not keep
    # yesterday's windows or allows_balance.
    billing = {**parsed, "checked_at": now, "fetched_at": now, "last_error": ""}
    extra, held_until, last_pct = apply_usage_guard(row, extra, parsed, enabled=pool_policy.guard_enabled("nanogpt"))
    extra["billing"] = billing
    accounts.update_extra(cred_id, extra, last_usage_percent=last_pct, usage_percent_at=now, pool_held_until=held_until)
    return billing


def _refresh_lock(cred_id: int) -> asyncio.Lock:
    return creds.refresh_lock(_refresh_locks, cred_id)


async def refresh_usage(cred, *, force: bool = False) -> dict | None:
    async with _refresh_lock(int(cred["id"])):
        row = await asyncio.to_thread(db.fetchone, "SELECT * FROM credentials WHERE id=?", (cred["id"],))
        if not row or row["disabled"]:
            return None
        billing = _billing(accounts.cred_extra(row))
        if not force and _usage_fresh(billing):
            return billing
        parsed, err = await fetch_usage(accounts.cred_secret(row))
        if parsed is None:
            return await asyncio.to_thread(_store_billing, row["id"], {}, error=err or "fetch failed")
        return await asyncio.to_thread(_store_billing, row["id"], parsed)


async def refresh_pool_usage(*, force: bool = False) -> None:
    rows = await asyncio.to_thread(
        db.fetchall,
        "SELECT c.* FROM credentials c JOIN sources s ON s.id=c.source_id WHERE s.type='nanogpt' AND c.disabled=0",
    )
    if not rows:
        return
    await pool_refresh.sweep("nanogpt", rows, lambda c: refresh_usage(c, force=force), "NanoGPT usage refresh", ttl=USAGE_TTL, force=force)


async def add_key(source_id: int, raw: str, donated_by: int, *, label: str = "") -> tuple[int | None, str]:
    """A pasted inference key. Validated with the usage endpoint, not a completion."""
    key = key_shape(raw)
    if not key:
        return None, "Enter a NanoGPT API key (sk-nano-…)."
    parsed, err = await fetch_usage(key)
    if parsed is None:
        if err in ("http 401", "http 403"):
            return None, "NanoGPT rejected that key. Copy an active key from nano-gpt.com/api."
        return None, "Could not validate this key. Check the connection and try again."
    try:
        cred_id = save_key(source_id, key, donated_by, label=label, auth_kind="api")
    except ValueError:
        return None, "That NanoGPT key is already linked to another account."
    _store_billing(cred_id, parsed)
    return cred_id, ""


# --- Provider discovery ---------------------------------------------------------

def _per_million(per_1k) -> float | None:
    rate = _as_float(per_1k)
    return round(rate * 1000, 4) if rate is not None and rate >= 0 else None


async def fetch_model_providers(upstream: str) -> list[dict] | None:
    """Providers NanoGPT can pin for one model, priced with its selection
    markup. Empty when the model has no provider selection; None when
    NanoGPT could not be reached and nothing is cached."""
    now = time.time()
    hit = _providers.get(upstream)
    if hit and now - hit[0] < PROVIDERS_TTL:
        return hit[1]
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.get(f"{_api()}/models/{quote(upstream, safe='')}/providers")
            r.raise_for_status()
            data = r.json()
    except (httpx.HTTPError, ValueError):
        return hit[1] if hit else None
    rows = []
    if isinstance(data, dict) and data.get("supportsProviderSelection") is not False:
        for p in data.get("providers") or []:
            if not isinstance(p, dict) or not isinstance(p.get("provider"), str) or not p["provider"]:
                continue
            price = p.get("pricing") if isinstance(p.get("pricing"), dict) else {}
            uptime = p.get("uptime") if isinstance(p.get("uptime"), dict) else {}
            pct = _as_float(uptime.get("uptimePct"))
            privacy = str(p.get("privacyPolicyUrl") or "")
            verification = p.get("verification") if isinstance(p.get("verification"), dict) else {}
            tokenizer = verification.get("tokenizer") if isinstance(verification.get("tokenizer"), dict) else {}
            tps, ttft = _as_float(p.get("tps")), _as_float(p.get("ttftMs"))
            rows.append(
                {
                    "slug": p["provider"][:64],
                    "name": str(p.get("displayName") or p["provider"])[:80],
                    "input": _per_million(price.get("inputPer1kTokens")),
                    "output": _per_million(price.get("outputPer1kTokens")),
                    "cache_read": _per_million(price.get("cacheReadInputPer1kTokens")),
                    "context": _as_int(p.get("maxInputTokens")),
                    "uptime": round(pct, 1) if pct is not None else None,
                    "up": p.get("available") is not False,
                    "quantization": str(p.get("quantization") or "")[:16],
                    "privacy_url": privacy[:300] if privacy.startswith("https://") else "",
                    "throughput": round(tps, 1) if tps is not None and tps >= 0 else None,
                    "latency": round(ttft / 1000, 2) if ttft is not None and ttft >= 0 else None,
                    # NanoGPT's tokenizer check: "failed" usually means a different model.
                    "verified": tokenizer.get("status") if tokenizer.get("status") in ("passed", "failed") else "",
                    "variants": [],
                }
            )
    if len(_providers) >= 512 and upstream not in _providers:
        _providers.pop(min(_providers, key=lambda k: _providers[k][0]), None)
    _providers[upstream] = (now, rows)
    return rows


# --- Chat -------------------------------------------------------------------------

def _clean_message(message, keep_cache: bool):
    if not isinstance(message, dict):
        return message
    out = {k: v for k, v in message.items() if not k.startswith("_fuse") and k != "claude_thinking"}
    if not keep_cache and isinstance(out.get("content"), list):
        out["content"] = [
            {k: v for k, v in part.items() if k != "cache_control"} if isinstance(part, dict) else part
            for part in out["content"]
        ]
    return out


def auto_caches(upstream: str, rec: dict) -> bool:
    """Paid Claude gets Fuse's one-hour cache helper, so its cache writes bill
    at 2x input rather than the catalog's five-minute rate."""
    return upstream.startswith("anthropic/") and not rec.get("subscription")


def chat_payload(body: dict, upstream: str, rec: dict, *, owner: bool, prefs: dict | None = None, covered: bool = False,
                 order: list[str] | None = None) -> dict:
    """`covered`: the model is subscription-included and the key's plan is
    active. Explicit cache controls (the body helper or inline cache_control
    markers, which clients like OpenCode add) bill such a request
    pay-as-you-go, so they are dropped there as on a borrowed key."""
    payload = {
        k: v for k, v in drop_cache_routing_fields(body).items()
        if not k.startswith("_fuse") and k not in ("session_id", "models")
    }
    if isinstance(payload.get("messages"), list):
        payload["messages"] = [_clean_message(m, owner and not covered) for m in payload["messages"]]
    payload["model"] = upstream
    effort = payload.pop("reasoning_effort", None)
    reasoning = payload.pop("reasoning", None)
    thinking = payload.pop("thinking", None)
    if effort is None and isinstance(reasoning, dict):
        effort = reasoning.get("effort")
    if effort is None and isinstance(thinking, dict) and thinking.get("type") == "disabled":
        effort = "none"
    mapped = map_effort(effort, rec.get("reasoning_efforts") or ())
    if mapped:
        payload["reasoning_effort"] = mapped
    # A provider whose output limit is below max_tokens is skipped, not
    # clamped, so an oversized budget can leave no provider at all.
    cap = rec.get("max_output_tokens")
    for field in ("max_tokens", "max_completion_tokens"):
        if cap and isinstance(payload.get(field), int) and payload[field] > cap:
            payload[field] = cap
    rest = {k: v for k, v in reasoning.items() if k != "effort"} if isinstance(reasoning, dict) else {}
    if owner and rest:
        payload["reasoning"] = rest
    fill_reasoning(payload)
    if not owner:
        return pool_policy.strip_borrowed(payload, _BORROWED_FIELDS)
    if covered:
        for field in ("prompt_caching", "promptCaching", "cache_control"):
            payload.pop(field, None)
    if auto_caches(upstream, rec) and not any(k in payload for k in ("prompt_caching", "promptCaching", "cache_control")):
        # Claude caches only with explicit markers. Explicit caching is
        # pay-as-you-go, which paid Claude models are anyway.
        payload["prompt_caching"] = {"enabled": True, "ttl": "1h"}
    if "provider" not in payload:
        provider = _provider_routing(prefs, upstream, covered=covered, order=order)
        if provider:
            payload["provider"] = provider
    return payload


def _provider_routing(prefs: dict | None, upstream: str, *, covered: bool, order: list[str] | None = None) -> dict:
    """Pins always (the user chose to pay for them); the order and precision
    floor only on a request that is pay-as-you-go anyway (not covered, or
    pinned), since any provider control takes a request off the plan."""
    out: dict = {}
    pins = ((prefs or {}).get("providers") or {}).get(upstream)
    if pins:
        out.update(only=list(pins), allow_fallbacks=True)
    steer = (prefs or {}).get("routing") or {}
    if covered and not pins:
        return out
    allowed = routing.quantizations(steer.get("min_precision"), steer.get("precision_unknown", True))
    if allowed:
        out["quantizations"] = allowed
    if steer.get("sort") in ("price", "throughput", "latency"):
        out["sort"] = steer["sort"]
    elif steer.get("sort") == "quality" and order:
        out["order"] = list(order)
    return out


def quality_order(rows: list[dict], prefs: dict, upstream: str) -> list[str]:
    """Provider ids, best first, among the pinned ones (if any) that clear the floor."""
    steer = prefs.get("routing") or {}
    pins = set((prefs.get("providers") or {}).get(upstream) or [])
    allowed = [r for r in rows if (not pins or r["slug"] in pins)
               and routing.precision_ok(r["quantization"], steer.get("min_precision"), steer.get("precision_unknown", True))]
    return [r["slug"] for r in routing.ranked(allowed, "quality")][: routing.ORDER_MAX]


async def png_gifs(messages):
    """NanoGPT takes PNG, JPEG and WebP only: re-encode GIF data URLs (first frame)."""
    if not isinstance(messages, list):
        return messages
    out = []
    for msg in messages:
        content = msg.get("content") if isinstance(msg, dict) else None
        if not isinstance(content, list):
            out.append(msg)
            continue
        parts = []
        for part in content:
            image = part.get("image_url") if isinstance(part, dict) and part.get("type") == "image_url" else None
            url = image.get("url") if isinstance(image, dict) else None
            if isinstance(url, str) and url.startswith("data:image/gif;base64,"):
                try:
                    decoded = await file_images.decode_image(base64.b64decode(url.split(",", 1)[1], validate=True))
                    part = {**part, "image_url": {**image, "url": f"data:{decoded['mime']};base64,{decoded['data']}"}}
                except (ValueError, binascii.Error, KeyError, OSError):
                    pass
            parts.append(part)
        out.append({**msg, "content": parts})
    return out


def _retry_after(headers: dict) -> float:
    """A per-key daily cap answers 429 with Retry-After up to midnight UTC."""
    seconds = _as_float((headers or {}).get("Retry-After"))
    return max(5.0, min(seconds, 86400.0)) if seconds is not None else 60.0


class NanoGPTSource:
    type_id = "nanogpt"

    def __init__(self, row, cfg: dict, creds):
        self.source_id = row["id"]
        self.name = row["name"]
        self.cfg = cfg
        self.creds = list(creds)

    async def models(self, *, user_id: int | None = None) -> list[str]:
        forced = catalog_forced.get()
        catalog = (None if forced else cached_catalog()) or await fetch_catalog(force=forced)
        if not catalog["by_id"]:
            raise RuntimeError("NanoGPT catalog unavailable")
        return [public_id(mid) for mid in catalog["by_id"]]

    async def chat(self, body: dict, *, session_id: str | None = None, user_id: int | None = None, affinity_id: str | None = None) -> ChatResult:
        requested = str(body.get("model") or "")
        catalog = cached_catalog() or await fetch_catalog()
        # pick() already resolved the public id. Some upstream ids themselves start with nanogpt/.
        upstream = requested if requested in catalog["by_id"] else upstream_id(requested)
        rec = catalog["by_id"].get(upstream)
        if rec is None:
            return ChatResult(status=404, body={"error": {"message": "That model is not in NanoGPT's catalog."}}, model=upstream)
        # Not throttled: a lent key waits on this refresh for a recent reading.
        refresh = pool_refresh.start("nanogpt", refresh_pool_usage, min_interval=0)
        uid = int(user_id) if user_id is not None else None

        def candidates():
            # filter_credentials already drops other users' keys that can spend
            # their owner's balance; paid models also skip every shared key.
            return pool_policy.filter_credentials(
                db.fetchall("SELECT * FROM credentials WHERE source_id=? AND disabled=0", (self.source_id,)),
                "nanogpt",
                user_id,
            )

        with db.read_memo():
            rows = await asyncio.to_thread(candidates)
            if any(_stale_loan(row, uid) for row in rows):
                # A lent key serves only on a recent reading: wait for the
                # refresh rather than refuse the request.
                await pool_refresh.wait(refresh)
                rows = await asyncio.to_thread(candidates)

            def usable(cred, extra) -> bool:
                # NanoGPT's own advice that this key can route nothing right now.
                if not credential_is_authed(cred, extra) or _billing(extra).get("recommended") == "unavailable":
                    return False
                # A lent key's reading must also be recent: the refresh above
                # was awaited for a stale one unless it failed.
                return pool_policy.donated_by(cred) == uid or (
                    rec["subscription"] and shareable(extra) and reading_recent(extra)
                )

            body = {**body, "messages": await png_gifs(body.get("messages"))}
            prefs = model_prefs(uid)
            order = None  # the "quality" order, read once a request will use it
            tried: set[int] = set()
            attempts: list[dict] = []
            # A refusal, not an outage: a 503 here read as transient and was retried.
            last = ChatResult(
                status=403,
                body={"error": {"message": "No NanoGPT account can serve this model for you.", "type": "permission_error"}},
                model=upstream,
            )
            prefer_id, hint_id, primary_id = await asyncio.to_thread(
                pool_refresh.pins, "nanogpt", session_id, affinity_id, uid)
        failover = Failover()
        now = datetime.now(timezone.utc)
        why: list = []
        while True:
            picked = pick_account(
                rows,
                kind="nanogpt",
                exclude=tried,
                is_held=lambda c: is_held(c, now),
                is_authed=usable,
                prefer_id=prefer_id,
                owner_id=uid,
                hint_id=hint_id,
                primary_id=primary_id,
                why=why,
            )
            if not picked:
                # `usable` also refuses keys that cannot serve this model, so
                # only a benched account explains more than the refusal above.
                if not tried and any(reason in ("cooling", "held") for _, reason in why):
                    last = explain_empty("nanogpt", why, model=upstream, user_id=user_id)
                if attempts and last.credential_id == attempts[-1].get("credential_id"):
                    attempts.pop()
                last.attempts = attempts
                return last
            cred, extra = picked
            cid = int(cred["id"])
            tried.add(cid)
            await asyncio.to_thread(note_pool_invoke, cid)
            owner = pool_policy.donated_by(cred) == uid
            covered = rec["subscription"] and billing_has_subscription(_billing(extra))
            steered = owner and (not covered or prefs["providers"].get(upstream)) and "provider" not in body
            if order is None and steered and prefs["routing"]["sort"] == "quality":
                found = await routing.bounded(fetch_model_providers(upstream))
                order = quality_order(found, prefs, upstream) if found else []
            payload = chat_payload(body, upstream, rec, owner=owner, prefs=prefs, covered=covered, order=order)
            request_ids: list[str] = []

            def capture(response, request_ids=request_ids):
                rid = response.headers.get("x-request-id") or ""
                if rid and all(32 <= ord(ch) < 127 for ch in rid):
                    request_ids.append(rid[:128])

            client = http_pool.client(httpx.Timeout(300.0, connect=15.0))
            stream_reserved = False
            try:
                reserve(cid)
                status, obj, stream, usage, headers = await openai_chat(
                    client, _api() + "/v1/chat/completions", _headers(accounts.cred_secret(cred)), payload, on_response=capture
                )
                # Use the actual payload after stripping a borrower's extras.
                # The stream collects its usage into this same dictionary.
                on_plan = covered and "provider" not in payload and not payload.get("billing_mode")
                usage["billing_lane"] = "subscription" if on_plan else "paid"
                if request_ids:
                    usage["provider_request_id"] = request_ids[-1]
                if stream is not None:
                    stream_reserved = True
                    failover.served()
                    return self._stream_result(stream, usage, cid, session_id, upstream, attempts)
                last = ChatResult(status=status, body=obj, usage=usage, credential_id=cid, model=upstream, response_headers=headers)
                if usage.get("failure_phase") in ("request_sent", "response_received"):
                    last.attempts = attempts
                    return last
                retry = False
                if status == 401:
                    if auth_failure_confirmed(cid):
                        disable_credential(cid, extra=cred["extra"])
                    last.status = 502
                    last.body = {"error": {"message": "NanoGPT rejected this account's key. Its owner needs to sign in again."}}
                    retry = True
                elif status in (402, 403) and not owner:
                    # A borrowed key that cannot spend balance refuses once its
                    # subscription is spent; the next account may still serve.
                    note_failure(cid, cooldown_seconds=300, limit=True)
                    retry = True
                elif status == 429:
                    note_failure(cid, cooldown_seconds=_retry_after(headers), limit=True)
                    retry = True
                elif status >= 500:
                    retry = failover.server_error(cid, status, 15, phase=usage.get("failure_phase", ""))
                if retry:
                    attempts.append({"credential_id": cid, "status": status, "usage": usage or {}})
                    last.attempts = attempts
                    continue
                if status == 200:
                    failover.served()
                    await asyncio.to_thread(bind, "nanogpt", session_id, cid)
                last.attempts = attempts
                return last
            finally:
                if not stream_reserved:
                    release(cid)

    def _stream_result(self, stream, collected: dict, cid: int, session_id: str | None, model: str, attempts: list[dict]) -> ChatResult:
        async def run():
            try:
                async for chunk in stream:
                    yield chunk
            finally:
                close = getattr(stream, "aclose", None)
                if close is not None:
                    await close()
                status = (collected or {}).get("stream_status")
                if status == "complete":
                    await asyncio.to_thread(bind, "nanogpt", session_id, cid)
                elif status == "failed":
                    note_failure(cid, cooldown_seconds=5, affinity_safe=True)

        result = ChatResult(status=200, stream=UsageStream(run(), collected, on_close=lambda: release(cid), cleanup=(stream.aclose,)), credential_id=cid, model=model)
        result.attempts = attempts
        return result
