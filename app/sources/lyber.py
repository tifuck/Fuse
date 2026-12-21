"""Lyber (api.lyber.ai): what its key preset (providers/presets.py) cannot
read on its own.

A Lyber plan is monthly usage credit spent per token at each model's rate,
beside any prepaid credit; there are no 5-hour or weekly windows. Keys are
plain API keys (lyber_prepaid_...): a website sign-in never stands in for one,
so a subscription is used and read with the same key as pay-as-you-go.

Prices come from the public catalog (GET /v1/catalog, no key). The plan read
is three free GETs: the balance, this UTC month's committed spend and the
account's serving limits, whose requests per minute are the only thing the
API says about the plan.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone

import httpx

from .. import db
from ..providers import creds
from ..providers.spec import CATALOG_TTL

BASE_URL = "https://api.lyber.ai/v1"
# Requests per minute per plan (lyber.ai/pricing, 2026-12-14). Prepaid-only
# accounts get 60 and no plan.
PLANS = {90: "starter", 300: "pro", 500: "max", 2000: "founder"}

_prices: tuple[float, dict] | None = None


def parse_catalog(payload) -> dict:
    """Micro-USD per million tokens by model id: {input, cached_input, output}."""
    out = {}
    for item in (payload.get("data") if isinstance(payload, dict) else None) or []:
        if not isinstance(item, dict) or not isinstance(item.get("id"), str):
            continue
        billing = item.get("billing") if isinstance(item.get("billing"), dict) else {}
        out[item["id"]] = {k: creds.positive_int(billing.get(f"{k}_micro_usdc_per_million_tokens"))
                           for k in ("input", "cached_input", "output")}
    return out


def price(model: str) -> dict | None:
    return ((_prices[1] if _prices else {}).get(model)) or None


def listed() -> list[str]:
    return list(_prices[1]) if _prices else []


async def refresh_due() -> None:
    """Refresh-loop job: re-read the public prices once they age past
    CATALOG_TTL, while anyone has a Lyber key. A failed read retries next loop."""
    if _prices and time.time() - _prices[0] < CATALOG_TTL:
        return
    has_key = await asyncio.to_thread(db.fetchone, "SELECT c.id FROM credentials c JOIN sources s ON s.id=c.source_id"
                                      " WHERE s.type='lyber' AND c.disabled=0 LIMIT 1")
    if has_key:
        await fetch_prices()


async def fetch_prices() -> None:
    """Load public rates, also usable for history after the last key was removed."""
    global _prices
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            r = await client.get(BASE_URL + "/catalog", headers={"Accept": "application/json"})
        prices = parse_catalog(r.json()) if r.status_code == 200 else {}
    except (httpx.HTTPError, ValueError):
        return
    if prices:
        _prices = (time.time(), prices)


def _rpm(data) -> int | None:
    """The requests-per-minute figure in a serving-limits reply.

    shortcut: Lyber documents the route but not its fields, so this takes the
    first whole number under a key naming a minute. Upgrade once it is documented."""
    items = data.items() if isinstance(data, dict) else enumerate(data) if isinstance(data, list) else ()
    for k, v in items:
        if isinstance(v, (dict, list)):
            found = _rpm(v)
        else:
            name = str(k).lower()
            found = creds.positive_int(v) if "minute" in name or "rpm" in name else None
        if found:
            return found
    return None


def _next_month(value) -> str:
    from ..plan_usage.windows import epoch

    start = epoch(value)
    if start is None:
        return ""
    first = datetime.fromtimestamp(start, timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return (first + timedelta(days=32)).replace(day=1).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_usage(credits, limits, serving) -> dict | None:
    """One Monthly window: this UTC month's committed spend over that spend
    plus the credit still available (plan, banked and prepaid together: what
    requests can reach). Renewal adds credit mid-month, so the percent falls
    there and plan cycles treat it as a reset. The plan comes from the
    serving limits' requests per minute."""
    if not isinstance(credits, dict) or not isinstance(limits, dict):
        return None
    account = limits.get("account") if isinstance(limits.get("account"), dict) else {}
    available, spent = creds.as_float(credits.get("available_micro_usdc")), creds.as_float(account.get("committed_micro"))
    if available is None or spent is None:
        return None
    total = max(0.0, spent) + max(0.0, available)
    return {
        "plan_type": PLANS.get(_rpm(serving) or 0, ""),
        "windows": [{"label": "Monthly", "percent": max(0.0, min(100.0, spent / total * 100)) if total > 0 else 100.0,
                     "starts_at": limits.get("month_start"), "resets_at": _next_month(limits.get("month_start"))}],
    }


async def read_usage(key: str) -> tuple[dict | None, str]:
    """The key preset's plan usage read (keyed.refresh_usage). A failed
    serving-limits read only leaves the plan unnamed."""
    headers = {"Authorization": f"Bearer {key}", "Accept": "application/json"}
    async with httpx.AsyncClient(timeout=15.0) as client:
        replies = await asyncio.gather(*(client.get(BASE_URL + path, headers=headers)
                                         for path in ("/credits", "/credits/limits", "/credits/serving-limits")))
    for r in replies[:2]:
        if r.status_code != 200:
            return None, f"plan_usage http {r.status_code}"
    serving = replies[2].json() if replies[2].status_code == 200 else None
    parsed = parse_usage(replies[0].json(), replies[1].json(), serving)
    if not parsed:
        return None, "plan_usage unexpected reply"
    # Keep the observed balance, but separate it from the plan meter.
    # No request can be attributed to included credit from this read.
    parsed["windows"][0].update(label="Monthly (plan, banked and prepaid)", group="mixed_credits")
    return parsed, ""
