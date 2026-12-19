"""Z.ai's ZCode endpoints for the free Start Plan: sign-in, promos, claim, balance.

Z.ai hands out free GLM tokens ("Start Plan" grants, weekend promos) only
through its ZCode app. These calls make the requests ZCode 4.x makes, with
its client headers, so a Fuse user can claim and spend them here. They work
with the user's ZCode account token (a JWT from signing in to Z.ai), never
with a Z.ai API key.

Every call goes to https://zcode.z.ai. Sign-in is ZCode's CLI flow: init a
flow with a random poll token, the user approves on chat.z.ai, the flow's
poll answers with the JWT. A claim needs a fresh Aliyun captcha proof
solved in the user's browser (captcha_config gives the scene).
"""

from __future__ import annotations

import re
import secrets
import time
import uuid

import httpx

from ..config import settings

ORIGIN = "https://zcode.z.ai"
# Used until the ZCode download page names a newer release.
FALLBACK_VERSION = "4.1.2"
VERSION_TTL = 6 * 3600
PLATFORM = "linux-x64"
TIMEOUT = 15.0
# The Start Plan's model API (Anthropic Messages).
MESSAGES_URL = f"{ORIGIN}/api/v1/zcode-plan/anthropic/v1/messages"
# What a flow answer may say; anything else is a failed flow.
FLOW_STATES = ("pending", "ready", "failed")

_version: tuple[float, str] | None = None
_DEVICE_NS = uuid.UUID("6f7f0c55-8f43-4f0e-9a1e-3c8a2e7b2a10")


class ZCodeError(Exception):
    """A ZCode call that failed: status is the HTTP status (0 when none), code
    the envelope's code when it sent one, message Z.ai's own text if any."""

    def __init__(self, message: str, *, status: int = 0, code=None):
        super().__init__(message)
        self.status = status
        self.code = code

    def retryable_claim(self) -> bool:
        """No definitive refusal: transport, rate limit, busy service or malformed success."""
        return (self.status in (408, 425, 429) or self.status >= 500
                or (self.status < 400 and self.code is None) or str(self.code) in ("3008", "3009", "3010"))


def device_mid(user_id: int | None = None) -> str:
    """ZCode's per-device id (X-Device-Mid), stable per Fuse user; the
    background check (user None) has one for this instance."""
    seed = f"{settings.app_secret or 'fuse'}:{user_id if user_id is not None else 'scout'}"
    return str(uuid.uuid5(_DEVICE_NS, seed))


def headers(user_id: int | None = None, jwt: str | None = None, version: str | None = None) -> dict:
    """ZCode's client headers (shared/zcode-source-headers.ts), plus the JWT."""
    ver = version or current_version()
    out = {
        "User-Agent": f"ZCode/{ver}",
        "HTTP-Referer": ORIGIN,
        "X-Title": "Z Code@electron",
        "X-ZCode-App-Version": ver,
        "X-Platform": PLATFORM,
        "X-Client-Language": "en-US",
        "X-Client-Timezone": "UTC",
        "X-Os-Category": "linux",
        "X-Device-Mid": device_mid(user_id),
        "Accept": "application/json",
    }
    if jwt:
        out["Authorization"] = f"Bearer {jwt}"
    return out


def current_version() -> str:
    return _version[1] if _version else FALLBACK_VERSION


def _newest(text: str) -> str | None:
    found = {tuple(int(p) for p in m.split(".")) for m in re.findall(r"releases/(\d+\.\d+\.\d+)/", text)}
    return ".".join(str(p) for p in max(found)) if found else None


async def refresh_version() -> str:
    """The newest ZCode release on its download page: promos may require the
    latest app, and every call names the version it claims to be."""
    global _version
    if _version and time.time() - _version[0] < VERSION_TTL:
        return _version[1]
    newest = None
    try:
        async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=True) as client:
            r = await client.get(ORIGIN + "/")
            if r.status_code == 200:
                newest = _newest(r.text)
    except httpx.HTTPError:
        pass
    _version = (time.time(), newest or current_version())
    return _version[1]


def _envelope(r: httpx.Response) -> dict:
    """The {code, msg, data} body with code 0, else a ZCodeError."""
    if r.status_code in (401, 403):
        raise ZCodeError("Z.ai sign-in expired or was refused", status=r.status_code)
    try:
        body = r.json()
    except ValueError:
        raise ZCodeError(f"Z.ai answered HTTP {r.status_code} without JSON", status=r.status_code) from None
    if not isinstance(body, dict):
        raise ZCodeError("Z.ai sent an unexpected answer", status=r.status_code)
    code = body.get("code")
    if r.status_code >= 400 or code not in (0, "0"):
        data = body.get("data") if isinstance(body.get("data"), dict) else {}
        message = data.get("message") if isinstance(data.get("message"), str) else ""
        raise ZCodeError(message.strip() or str(body.get("msg") or f"Z.ai answered HTTP {r.status_code}")[:300],
                         status=r.status_code, code=code)
    return body


async def _get(path: str, *, user_id: int | None = None, jwt: str | None = None, params: dict | None = None) -> dict:
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
        try:
            r = await client.get(ORIGIN + path, params=params, headers=headers(user_id, jwt))
        except httpx.HTTPError as exc:
            raise ZCodeError(f"Z.ai unreachable: {type(exc).__name__}") from None
    return _envelope(r)


def _version_params() -> dict:
    return {"app_version": current_version(), "platform": PLATFORM}


# ---------------------------------------------------------------- sign-in


async def start_flow(user_id: int) -> dict:
    """Starts ZCode's CLI sign-in. The user opens authorize_url (chat.z.ai);
    poll_flow with the same poll_token answers once they approved."""
    poll_token = secrets.token_hex(32)
    hdrs = {**headers(user_id), "Authorization": f"Bearer {poll_token}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
        try:
            r = await client.post(ORIGIN + "/api/v1/oauth/cli/init", json={"provider": "zai"}, headers=hdrs)
        except httpx.HTTPError as exc:
            raise ZCodeError(f"Z.ai unreachable: {type(exc).__name__}") from None
    data = _envelope(r).get("data") or {}
    flow_id = str(data.get("flow_id") or "").strip()
    url = str(data.get("authorize_url") or "").strip()
    try:
        lifetime = float(data["expires_at"]) - float(data.get("server_time") or time.time())
        interval = max(1.0, float(data.get("poll_interval_sec") or 2))
    except (KeyError, TypeError, ValueError):
        lifetime, interval = 0.0, 2.0
    host = httpx.URL(url).host if url.startswith("https://") else ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", flow_id) or not (host == "z.ai" or host.endswith(".z.ai")) \
            or lifetime <= interval:
        raise ZCodeError("Z.ai sent an invalid sign-in flow")
    return {"flow_id": flow_id, "poll_token": poll_token, "authorize_url": url,
            "expires_at": time.time() + lifetime, "interval": interval}


async def poll_flow(user_id: int, flow_id: str, poll_token: str) -> dict:
    """{"status": "pending"} until approved, then status ready with the JWT
    and the account (user_id, email, name); failed when Z.ai refused."""
    hdrs = {**headers(user_id), "Authorization": f"Bearer {poll_token}"}
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
        try:
            r = await client.get(f"{ORIGIN}/api/v1/oauth/cli/poll/{flow_id}", headers=hdrs)
        except httpx.HTTPError:
            return {"status": "pending"}
    if r.status_code in (408, 429) or r.status_code >= 500:
        return {"status": "pending"}
    try:
        data = _envelope(r).get("data") or {}
    except ZCodeError as exc:
        return {"status": "failed", "error": str(exc)}
    status = str(data.get("status") or "")
    if status == "pending":
        return {"status": "pending"}
    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    token = str(data.get("token") or "").strip()
    zcode_user = str(user.get("user_id") or "").strip()
    if status != "ready" or not token or not zcode_user:
        return {"status": "failed", "error": "Z.ai did not finish the sign-in"}
    return {"status": "ready", "jwt": token, "zcode_user_id": zcode_user[:128],
            "email": str(user.get("email") or "")[:200], "name": str(user.get("name") or "")[:200]}


def jwt_expiry(jwt: str) -> float | None:
    """The JWT's exp (Unix seconds), read without checking the signature, as
    ZCode does; None when it has none."""
    import base64
    import json

    try:
        part = jwt.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        exp = float(claims.get("exp"))
        return exp if exp > 0 else None
    except (IndexError, ValueError, TypeError, AttributeError):
        return None


# ------------------------------------------------------------------ promos


async def client_configs(jwt: str | None = None, user_id: int | None = None) -> dict:
    """ZCode's remote config: the captcha scene and the standing Start Plan offer."""
    body = await _get("/api/v1/client/configs", user_id=user_id, jwt=jwt, params=_version_params())
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    return data.get("configs") if isinstance(data.get("configs"), dict) else {}


def captcha_config(configs: dict) -> dict | None:
    """{region, prefix, scene_id}, or None when Z.ai turned the captcha off."""
    cap = configs.get("captcha")
    if not isinstance(cap, dict) or cap.get("enabled") is False:
        return None
    out = {k: str(cap.get(src) or "").strip() for k, src in (("region", "region"), ("prefix", "prefix"), ("scene_id", "sceneId"))}
    if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", v) for v in out.values()):
        return None
    return out


def _entitlement(raw) -> dict | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("show_name") or raw.get("showName") or "").strip()[:80]
    units = raw.get("grant_units", raw.get("grantUnits"))
    try:
        units = int(units)
    except (TypeError, ValueError):
        units = 0
    if not name or units <= 0:
        return None
    effective = raw.get("effective_at", raw.get("effectiveAt"))
    return {"model": name, "tokens": units,
            "period": str(raw.get("period") or "").strip()[:20],
            "effective_at": int(effective) if isinstance(effective, (int, float)) and effective > 0 else None}


def _plan(raw, source: str) -> dict | None:
    if not isinstance(raw, dict):
        return None
    plan_id = str(raw.get("plan_id") or raw.get("planId") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", plan_id):
        return None
    ents = [e for e in (_entitlement(x) for x in raw.get("entitlements") or []) if e]
    return {"plan_id": plan_id, "name": str(raw.get("name") or plan_id).strip()[:120],
            "description": str(raw.get("description") or "").strip()[:500],
            "priority": int(raw.get("priority") or 0) if isinstance(raw.get("priority"), (int, float)) else 0,
            "entitlements": ents, "source": source}


def standing_offer(configs: dict) -> dict | None:
    """The Start Plan ZCode offers everyone (configs.startPlanPreview)."""
    return _plan(configs.get("startPlanPreview"), "config")


async def claimable(jwt: str, user_id: int | None = None) -> list[dict]:
    """The plans this account can claim now (billing/preview), by priority."""
    body = await _get("/api/v1/zcode-plan/billing/preview", user_id=user_id, jwt=jwt, params=_version_params())
    data = body.get("data") if isinstance(body.get("data"), dict) else {}
    plans = [p for p in (_plan(x, "preview") for x in data.get("plans") or []) if p]
    return sorted(plans, key=lambda p: -p["priority"])


async def campaigns(jwt: str | None = None, user_id: int | None = None) -> list[dict]:
    """Plan ids ZCode's in-app promos offer (marketing/touch claim buttons)."""
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
        try:
            r = await client.get(ORIGIN + "/api/v1/marketing/touch", params={"seq": 0},
                                 headers=headers(user_id, jwt))
        except httpx.HTTPError as exc:
            raise ZCodeError(f"Z.ai unreachable: {type(exc).__name__}") from None
    data = _envelope(r).get("data") or {}
    found: dict[str, dict] = {}
    for delivery in data.get("deliveries") or []:
        if not isinstance(delivery, dict):
            continue
        content = delivery.get("banner") or delivery.get("popup") or {}
        buttons = list(content.get("buttons") or []) if isinstance(content, dict) else []
        for button in buttons:
            action = button.get("action") if isinstance(button, dict) else None
            if not isinstance(action, dict) or action.get("type") != "claim_zcode_plan":
                continue
            plan_id = str((action.get("args") or {}).get("plan_id") or "").strip()
            if re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", plan_id):
                found.setdefault(plan_id, {"plan_id": plan_id, "name": plan_id, "description": "",
                                           "priority": int(delivery.get("priority") or 0), "entitlements": [],
                                           "source": "touch", "campaign_id": str(delivery.get("campaign_id") or "")[:128]})
    return list(found.values())


# ------------------------------------------------------------------- claim


async def claim(jwt: str, user_id: int, plan_id: str, captcha_param: str, captcha_region: str) -> dict:
    """Claims plan_id with a captcha proof the user just solved. Returns the
    plan as granted ({plan_id, status, starts_at, ends_at}); a refusal raises
    ZCodeError with Z.ai's own message (already claimed, sold out, ...)."""
    hdrs = {**headers(user_id, jwt), "Content-Type": "application/json",
            "X-Aliyun-Captcha-Verify-Param": captcha_param}
    if captcha_region:
        hdrs["X-Aliyun-Captcha-Verify-Region"] = captcha_region
    async with httpx.AsyncClient(timeout=TIMEOUT, follow_redirects=False) as client:
        try:
            r = await client.post(ORIGIN + "/api/v1/zcode-plan/billing/claim", json={"plan_id": plan_id}, headers=hdrs)
        except httpx.HTTPError as exc:
            raise ZCodeError(f"Z.ai unreachable: {type(exc).__name__}") from None
    body = _envelope(r)
    data = body.get("data")
    plan = data.get("plan") if isinstance(data, dict) else None
    if not isinstance(plan, dict) or not plan:
        raise ZCodeError("Z.ai did not confirm the claim", status=r.status_code)
    return {"plan_id": str(plan.get("plan_id") or plan_id)[:128], "status": str(plan.get("status") or "")[:32],
            "starts_at": plan.get("starts_at") if isinstance(plan.get("starts_at"), (int, float)) else None,
            "ends_at": plan.get("ends_at") if isinstance(plan.get("ends_at"), (int, float)) else None}


# ----------------------------------------------------------------- balance


def _num(value) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out else None


def _seconds(value) -> int | None:
    num = _num(value)
    if num is None or num <= 0:
        return None
    return int(num / 1000) if num > 1e12 else int(num)


def parse_balance(data: dict) -> dict:
    """billing/balance as Fuse keeps it: the active plans and one bucket per
    model grant {model, total, remaining, period, resets_at, expires_at,
    starts_at}. A bucket not yet started or already expired stays listed
    with its times; usable() decides."""
    data = data if isinstance(data, dict) else {}
    plans = []
    names: dict[str, str] = {}
    starts: dict[str, int | None] = {}
    for raw in data.get("plans") or []:
        if not isinstance(raw, dict):
            continue
        plans.append({"plan_id": str(raw.get("plan_id") or "")[:128], "name": str(raw.get("name") or raw.get("plan_name") or "Start Plan")[:120],
                      "status": str(raw.get("status") or "")[:32],
                      "starts_at": _seconds(raw.get("starts_at")), "ends_at": _seconds(raw.get("ends_at"))})
        for ent in raw.get("entitlements") or []:
            if isinstance(ent, dict) and ent.get("entitlement_id"):
                names[str(ent["entitlement_id"])] = str(ent.get("period") or "")
                starts[str(ent["entitlement_id"])] = _seconds(ent.get("effective_at"))
    buckets = []
    for raw in data.get("balances") or []:
        if not isinstance(raw, dict):
            continue
        model = str(raw.get("show_name") or raw.get("model") or raw.get("model_name") or raw.get("meter_name") or "").strip()[:80]
        total = _num(raw.get("total_units", raw.get("grant_units", raw.get("total"))))
        remaining = _num(raw.get("remaining_units", raw.get("remaining")))
        if not model or total is None or total <= 0 or remaining is None:
            continue
        caps = [str(c).removeprefix("model:") for c in raw.get("capabilities") or [] if str(c).strip()]
        ent_id = str(raw.get("entitlement_id") or "")
        buckets.append({
            "model": model,
            "models": [c[:80] for c in caps][:12],
            "total": int(total),
            "remaining": int(max(0.0, min(total, remaining))),
            "period": str(raw.get("period") or names.get(ent_id, ""))[:20],
            "starts_at": _seconds(raw.get("effective_at")) or starts.get(ent_id),
            "resets_at": _seconds(raw.get("period_end")),
            "expires_at": _seconds(raw.get("expires_at")),
        })
    return {"plans": plans, "buckets": buckets, "server_time": _seconds(data.get("server_time"))}


async def balance(jwt: str, user_id: int) -> dict:
    body = await _get("/api/v1/zcode-plan/billing/balance", user_id=user_id, jwt=jwt,
                      params={"app_version": current_version()})
    return parse_balance(body.get("data") or {})


def _norm(model: str) -> str:
    return re.sub(r"[^a-z0-9.]+", "-", str(model or "").lower()).strip("-")


def usable(bucket: dict, now: float | None = None) -> bool:
    """A bucket with tokens left, started and not expired."""
    now = time.time() if now is None else now
    if bucket.get("remaining", 0) <= 0:
        return False
    if bucket.get("starts_at") and bucket["starts_at"] > now:
        return False
    return not (bucket.get("expires_at") and bucket["expires_at"] <= now)


def bucket_for(snapshot: dict | None, model: str, now: float | None = None, *, any_state: bool = False) -> dict | None:
    """The usable bucket that serves `model` (a Fuse id like glm-5.4), the
    one with the most left; None when the Start Plan cannot serve it.
    any_state: also a spent, expired or not yet started one (for display),
    a usable one first."""
    want = _norm(model)
    best = None
    for bucket in (snapshot or {}).get("buckets") or []:
        names = {_norm(bucket.get("model"))} | {_norm(m) for m in bucket.get("models") or []}
        if want not in names:
            continue
        ok = usable(bucket, now)
        if not ok and not any_state:
            continue
        rank = (ok, bucket["remaining"])
        if best is None or rank > best[0]:
            best = (rank, bucket)
    return best[1] if best else None


def upstream_model(model: str) -> str:
    """The Start Plan's name for a Fuse model id: GLM-5.4 for glm-5.4."""
    return str(model or "").strip().upper().replace("-FLASH", "-Flash").replace("-TURBO", "-Turbo")
