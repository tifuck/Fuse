"""RouterPlus Pass metering and OAuth (which issues a personal inference key)."""
from __future__ import annotations

import base64
import hashlib
import re
import secrets
from urllib.parse import urlencode

import httpx

from .. import db
from ..plan_usage import catalog
from ..providers import creds

PASS_MODEL = "deepseek/deepseek-v4.1-flash-1214"
PASS_TIERS = ("pass", "pass_plus", "pass_max")


def pass_options() -> list[dict]:
    rows = db.fetchall("SELECT * FROM sub_plans WHERE provider='routerplus' ORDER BY price_micros")
    return [{"tier": p["tier"], "label": p["label"], "price": (catalog.monthly_cost(None, p) or 0) / 1e6,
             "allowance": catalog.published(p).get("30d")} for p in rows if p["tier"] in PASS_TIERS]


def pass_value(conn, credential_id: int | None, model: str, usage: dict, at: str) -> int | None:
    """API value in micros for a zero-debit Pass call. Zero alone can also mean BYOK."""
    if not credential_id or model != PASS_MODEL or usage.get("byok") or usage.get("submicro_charge"):
        return None
    plan = conn.execute(
        "SELECT p.tier FROM credential_plans cp JOIN sub_plans p ON p.id=cp.plan_id"
        " WHERE cp.credential_id=? AND p.provider='routerplus' AND cp.confirmed=1 AND cp.started_at<=?"
        " AND (cp.ended_at IS NULL OR cp.ended_at>?) ORDER BY cp.id DESC LIMIT 1", (credential_id, at, at),
    ).fetchone()
    if not plan or plan["tier"] not in PASS_TIERS:
        return None
    # The Pass always draws at DeepSeek peak, not the marketplace's daily rate.
    # https://app.routerplus.com/docs/pricing#routerplus-pass
    def tokens(name):
        return max(0, creds.as_int(usage.get(name)) or 0)

    prompt = tokens("prompt_tokens")
    cached = min(prompt, tokens("cached_tokens"))
    output = tokens("output_tokens") or max(tokens("completion_tokens"), tokens("reasoning_tokens"))
    return min(db.SQLITE_INT_MAX, ((prompt - cached) * 300_000 + cached * 6_000 + output * 1_200_000) // 1_000_000)


def start_login(redirect_uri: str) -> dict:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(24)
    # RouterPlus preserves the callback's query, not a separate OAuth state parameter.
    callback = f"{redirect_uri}?state={state}"
    query = urlencode({"callback_url": callback, "code_challenge": challenge,
                       "code_challenge_method": "S256", "key_label": "Fuse"})
    return {"state": state, "verifier": verifier, "callback_url": callback,
            "auth_url": f"https://app.routerplus.com/auth?{query}"}


async def exchange_code(code: str, pending: dict) -> str:
    """ValueError carries a safe message, never the upstream response."""
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            response = await client.post("https://api.routerplus.com/api/v1/auth/keys", json={
                "code": code, "code_verifier": pending["verifier"], "code_challenge_method": "S256",
                "redirect_uri": pending["callback_url"],
            })
    except httpx.HTTPError:
        raise ValueError("Could not reach RouterPlus. Try again.") from None
    if response.status_code == 404:
        raise ValueError("RouterPlus sign-in is not available in this region. Use an API key instead.")
    if response.status_code != 200:
        raise ValueError("RouterPlus did not accept that sign-in. Try again or use an API key.")
    try:
        data = response.json()
    except ValueError:
        data = None
    key = data.get("key") if isinstance(data, dict) else None
    if not isinstance(key, str) or not re.fullmatch(r"tm_vk_[0-9a-fA-F]{48}", key):
        raise ValueError("RouterPlus did not return a valid inference key. Try again or use an API key.")
    return key
