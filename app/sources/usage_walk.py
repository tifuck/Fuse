"""Paced background refresh of paid pool usage.

The stalest live credentials first, a few per hop (more in a bigger pool, so
each is read about every WALK_CYCLE), with a sleep between hops, and none read
again within WALK_MIN_AGE. Free ChatGPT plans are skipped. Page loads never call this.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from .. import accounts, db
from ..providers import registry
from . import chatgpt as chatgpt_mod
from . import cursor as cursor_mod
from . import devin as devin_mod
from . import grok as grok_mod
from . import keyed as keyed_mod
from . import kimi as kimi_mod
from . import mimo as mimo_mod
from . import nanogpt as nanogpt_mod
from . import openrouter as openrouter_mod
from . import refuseless as refuseless_mod
from . import pool_refresh
from . import zai as zai_mod
from .pool_pick import CHATGPT_FREE_PLANS, chatgpt_plan_type

logger = logging.getLogger(__name__)

WALK_PAUSE = 20.0
# Each walkable account is read about this often: as if the walk paused
# WALK_CYCLE / n seconds between reads (WALK_MIN_PAUSE to WALK_PAUSE). main.py
# sleeps WALK_PAUSE between hops, so a shorter pause means more reads per hop.
WALK_CYCLE = 1800.0
WALK_MIN_PAUSE = 2.0
# An account read this recently is not read again: a pool too small to fill
# WALK_CYCLE at one read per WALK_PAUSE idles until its stalest account ages
# past it, instead of re-reading every account every few minutes.
WALK_MIN_AGE = WALK_CYCLE
WALK_KINDS = tuple(spec.id for spec in registry.specs() if spec.usage_walk)
# Credential id -> when its last refresh raised. A failing refresher never
# stamps checked_at, so without this the walk would retry that one forever.
_failed_at: dict[int, datetime] = {}


def _parse_ts(ts: str) -> datetime | None:
    if not ts:
        return None
    raw = str(ts).strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1]
    parsed: datetime | None = None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%S.%f"):
            try:
                parsed = datetime.strptime(raw.split("+")[0], fmt)
                break
            except ValueError:
                continue
    if parsed is None:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _checked_at(extra: dict) -> str:
    billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
    info = extra.get("key_info") if isinstance(extra.get("key_info"), dict) else {}
    plan = extra.get("plan_usage") if isinstance(extra.get("plan_usage"), dict) else {}
    return str(
        billing.get("checked_at")
        or billing.get("fetched_at")
        or info.get("checked_at")
        or info.get("fetched_at")
        or plan.get("checked_at")
        or ""
    )


def _is_paid(kind: str, extra: dict) -> bool:
    billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
    if kind == "chatgpt":
        plan = chatgpt_plan_type(extra)
        if not plan:
            return True
        return plan not in CHATGPT_FREE_PLANS
    if kind == "openrouter":
        info = extra.get("key_info") if isinstance(extra.get("key_info"), dict) else {}
        return not bool(info.get("is_free_tier"))
    if kind == "grok":
        return grok_mod.billing_has_subscription(billing) or not billing.get("fetched_at")
    if kind == "zai":
        return zai_mod.billing_has_subscription(billing) or not billing.get("fetched_at")
    if kind == "kimi":
        return kimi_mod.billing_has_subscription(billing) or not billing.get("fetched_at")
    if kind == "mimo":
        return mimo_mod.billing_has_subscription(billing) or not billing.get("fetched_at")
    if kind in ("devin", "cursor", "nanogpt", "refuseless"):
        return True
    return _usage_preset(kind) is not None


def _usage_preset(kind: str):
    """The key preset whose plan usage route the walk reads (OpenCode Go,
    Ollama Cloud), or None."""
    p = keyed_mod.preset(kind)
    return p if p is not None and p.usage else None


def usage_targets() -> list[tuple[str, object]]:
    return [(kind, row) for kind, row, _ in _targets()]


def _targets() -> list[tuple[str, object, datetime]]:
    placeholders = ",".join("?" * len(WALK_KINDS))
    rows = db.fetchall(
        f"""SELECT c.id, c.extra, s.type AS source_type
            FROM credentials c JOIN sources s ON s.id=c.source_id
            WHERE c.disabled=0 AND s.type IN ({placeholders})
            ORDER BY c.id""",
        WALK_KINDS,
    )
    targets: list[tuple[str, object, datetime]] = []
    for row in rows:
        kind = str(row["source_type"] or "")
        try:
            extra = accounts.cred_extra(row)
        except Exception:
            # One unreadable row must not stall the walk for every account.
            logger.warning("Usage walk skipped unreadable %s credential %s", kind, row["id"], exc_info=True)
            continue
        if not _is_paid(kind, extra) or pool_refresh.paused(kind):
            continue
        when = _parse_ts(_checked_at(extra)) or datetime.min.replace(tzinfo=timezone.utc)
        when = max(when, _failed_at.get(int(row["id"]), when))
        targets.append((kind, row, when))
    targets.sort(key=lambda item: (item[2], int(item[1]["id"])))
    return targets


def _hop_size(walkable: int) -> int:
    pause = min(max(WALK_CYCLE / max(walkable, 1), WALK_MIN_PAUSE), WALK_PAUSE)
    return max(1, round(WALK_PAUSE / pause))


def _next_targets() -> list[tuple[str, object]]:
    targets = _targets()
    now = datetime.now(timezone.utc)
    picked = []
    for kind, row, when in targets[:_hop_size(len(targets))]:
        if (now - when).total_seconds() < WALK_MIN_AGE:
            break
        cred = db.fetchone(
            """SELECT c.*, s.type AS source_type
               FROM credentials c JOIN sources s ON s.id=c.source_id WHERE c.id=?""",
            (row["id"],),
        )
        if cred:
            picked.append((kind, cred))
    return picked


async def refresh_one_usage(kind: str, cred):
    if kind == "grok":
        return await grok_mod.refresh_billing(cred, force=True)
    elif kind == "chatgpt":
        return await chatgpt_mod.refresh_usage(cred, force=True)
    elif kind == "zai":
        return await zai_mod.refresh_quota(cred, force=True)
    elif kind == "devin":
        return await devin_mod.refresh_status(cred, force=True)
    elif kind == "kimi":
        return await kimi_mod.refresh_quota(cred, force=True)
    elif kind == "mimo":
        return await mimo_mod.refresh_quota(cred, force=True)
    elif kind == "cursor":
        return await cursor_mod.refresh_quota(cred, force=True)
    elif kind == "openrouter":
        return await openrouter_mod.refresh_key_info(cred, force=True)
    elif kind == "nanogpt":
        return await nanogpt_mod.refresh_usage(cred, force=True)
    elif kind == "refuseless":
        return await refuseless_mod.refresh_usage(cred, force=True)
    elif (preset := _usage_preset(kind)) is not None:
        return await keyed_mod.refresh_usage(preset, cred, force=True)
    else:
        # Counted as a failure, so an unhandled kind goes to the back of the
        # walk instead of staying its stalest account forever.
        raise ValueError(f"no usage refresh for {kind}")


async def walk_next() -> str | None:
    """Refresh the stalest paid accounts, as many at once as the pool's size
    calls for. Returns their 'kind:id', comma-separated, or None."""
    targets = await asyncio.to_thread(_next_targets)
    if not targets:
        return None
    return ",".join(await asyncio.gather(*(_walk_one(kind, cred) for kind, cred in targets)))


async def _walk_one(kind: str, cred) -> str:
    try:
        pool_refresh.note_result(kind, await refresh_one_usage(kind, cred))
    except Exception:
        logger.warning("Usage walk failed for %s credential %s", kind, cred["id"], exc_info=True)
        _failed_at[int(cred["id"])] = datetime.now(timezone.utc)
        return f"{kind}:{cred['id']}"
    _failed_at.pop(int(cred["id"]), None)
    return f"{kind}:{cred['id']}"
