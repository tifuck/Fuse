from __future__ import annotations

import json
import math
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone, tzinfo

from . import accounts, db
from .providers import registry
from .sources import PROVIDER_LABELS
from .sources import chatgpt as chatgpt_mod
from .sources import grok as grok_mod
from .sources import kimi as kimi_mod
from .sources import mimo as mimo_mod
from .sources import antigravity as antigravity_mod
from .sources import claude as claude_mod
from .sources import cursor as cursor_mod
from .sources import nanogpt as nanogpt_mod
from .sources import refuseless as refuseless_mod
from .sources import zai as zai_mod
from .sources.pool_pick import (
    CHATGPT_FREE_PLANS,
    USAGE_BUSY,
    chatgpt_plan_type,
    chatgpt_usage_percent,
    grok_usage_percent,
    kimi_usage_percent,
    mimo_usage_percent,
    zai_usage_percent,
)

PRODUCT_NAMES = {
    "GrokBuild": "Build",
    "GrokChat": "Chat",
    "GrokVoice": "Voice",
    "GrokImagine": "Imagine",
    "GrokAPI": "API",
}


def format_usd_cents(cents: int | None) -> str:
    n = int(cents or 0)
    sign = "-" if n < 0 else ""
    n = abs(n)
    return f"{sign}${n / 100:,.2f}"


def format_usd_micros(micros: int | None) -> str:
    n = int(micros or 0)
    if n == 0:
        return "$0.00"
    dollars = n / 1_000_000
    sign = "-" if dollars < 0 else ""
    dollars = abs(dollars)
    if dollars >= 1:
        return f"{sign}${dollars:,.2f}"
    text = f"{sign}${dollars:,.6f}".rstrip("0").rstrip(".")
    return text if text not in ("$", "-$", "") else f"{sign}$0.00"


def format_duration(seconds) -> str:
    try:
        s = int(max(0, float(seconds)))
    except (TypeError, ValueError):
        return ""
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    hours, rem = divmod(s, 3600)
    if hours < 48:
        mins = rem // 60
        return f"{hours}h {mins}m" if mins else f"{hours}h"
    days, rem_h = divmod(hours, 24)
    return f"{days}d {rem_h}h" if rem_h else f"{days}d"


def format_pct(n) -> str | None:
    if n is None:
        return None
    try:
        v = float(n)
    except (TypeError, ValueError):
        return None
    text = f"{v:.1f}".rstrip("0").rstrip(".")
    return text + "%"


# The viewer's time zone for labels and day buckets. DisplayZoneMiddleware
# (app/main.py) sets it per request from the fuse_tz cookie static/time.js writes.
display_zone: ContextVar[tzinfo] = ContextVar("display_zone", default=timezone.utc)


def format_when(ts: str | None) -> str:
    if not ts:
        return ""
    raw = str(ts).replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(display_zone.get())
    except ValueError:
        return str(ts)
    return dt.strftime("%d %b %Y %H:%M %Z").lstrip("0")


def period_label(kind: str | None) -> str:
    t = (kind or "").upper()
    if "WEEK" in t:
        return "Weekly"
    if "MONTH" in t:
        return "Monthly"
    if "DAY" in t:
        return "Daily"
    if "HOUR" in t:
        return "5-hour"
    if "CREDIT" in t:
        return "Credits"
    return "Usage"


def _as_float(v) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def format_usd_dollars(micros: int | None) -> str:
    return f"${int(micros or 0) / 1_000_000:,.2f}"


def plan_type_label(value: str | None) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    return raw[:1].upper() + raw[1:].lower()


def _usage_row(row) -> dict:
    prompt = int(row["prompt_tokens"] or 0)
    completion = int(row["completion_tokens"] or 0)
    output = int(row["output_tokens"] or 0) or max(completion, int(row["reasoning_tokens"] or 0))
    reasoning = min(int(row["reasoning_tokens"] or 0), output)
    visible = min(int(row["visible_tokens"] or 0) or max(output - reasoning, 0), output)
    cached = min(int(row["cached_tokens"] or 0), prompt)
    cache_write = min(int(row["cache_write_tokens"] or 0), max(prompt - cached, 0))
    audio = int(row["audio_tokens"] or 0)
    image = int(row["image_tokens"] or 0)
    total = int(row["total_tokens"] or 0) or (prompt + output)
    requests = int(row["requests"] or 0)
    cost = int(row["cost_micros"] or 0)
    return {
        "prompt_tokens": prompt,
        "uncached_tokens": max(prompt - cached - cache_write, 0),
        "completion_tokens": completion,
        "output_tokens": output,
        "visible_tokens": visible,
        "reasoning_tokens": reasoning,
        "cached_tokens": cached,
        "cache_write_tokens": cache_write,
        "audio_tokens": audio,
        "image_tokens": image,
        "total_tokens": total,
        "requests": requests,
        "cost_micros": cost,
        "cost_label": format_usd_micros(cost) if cost else "",
        "last_model": row["last_model"] or "",
    }


def _empty_totals() -> dict:
    return _usage_row(
        {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "output_tokens": 0,
            "visible_tokens": 0,
            "reasoning_tokens": 0,
            "cached_tokens": 0,
            "cache_write_tokens": 0,
            "audio_tokens": 0,
            "image_tokens": 0,
            "total_tokens": 0,
            "requests": 0,
            "cost_micros": 0,
            "last_model": "",
        }
    )


def _add(dst: dict, src: dict) -> None:
    for k in (
        "prompt_tokens",
        "uncached_tokens",
        "completion_tokens",
        "output_tokens",
        "visible_tokens",
        "reasoning_tokens",
        "cached_tokens",
        "cache_write_tokens",
        "audio_tokens",
        "image_tokens",
        "total_tokens",
        "requests",
        "cost_micros",
    ):
        dst[k] = dst.get(k, 0) + src[k]
    if src.get("last_model"):
        dst["last_model"] = src["last_model"]


def current_usage(user_id: int) -> dict:
    keys = []
    totals = _empty_totals()
    for row in accounts.keys_for(user_id):
        item = _usage_row(row)
        item.update(
            {
                "id": row["id"],
                "name": row["name"],
                "prefix": row["prefix"],
                "created_at": row["created_at"],
                "last_used_at": row["last_used_at"] or "",
                "updated_at": row["usage_updated_at"] or "",
            }
        )
        keys.append(item)
        _add(totals, item)
    totals["cost_label"] = format_usd_micros(totals["cost_micros"]) if totals["cost_micros"] else ""

    peak = max((p["total_tokens"] for p in keys), default=0)
    providers = []
    for row in db.provider_usage_for(user_id):
        item = _usage_row(row)
        pid = row["provider"]
        item.update(
            {
                "id": pid,
                "name": PROVIDER_LABELS.get(pid, pid or "Unknown"),
                "updated_at": row["updated_at"] or "",
            }
        )
        providers.append(item)
    pmax = max((p["total_tokens"] for p in providers), default=0)
    for p in providers:
        p["fill"] = min(100, round((p["total_tokens"] * 100) / pmax)) if pmax else 0

    if providers:
        totals = _empty_totals()
        for item in providers:
            _add(totals, item)
        totals["cost_label"] = format_usd_micros(totals["cost_micros"]) if totals["cost_micros"] else ""

    mix_parts = [
        # Non-overlapping categories: cached reads are part of prompt tokens,
        # reasoning is part of generated output. Summing these never
        # double-counts a token.
        ("uncached input", totals["uncached_tokens"]),
        ("cached read", totals["cached_tokens"]),
        ("visible output", totals["visible_tokens"]),
        ("reasoning", totals["reasoning_tokens"]),
    ]
    mix_sum = sum(v for _, v in mix_parts) or 0
    mix = []
    for name, val in mix_parts:
        mix.append(
            {
                "name": name,
                "tokens": val,
                "share": round((val * 100) / mix_sum) if mix_sum else 0,
                "flex": max(val, 0) or (0.0001 if mix_sum == 0 else 0),
            }
        )

    return {
        "api_keys": keys,
        "providers": providers,
        "totals": totals,
        "mix": mix,
        "has_usage": bool(totals["requests"] or totals["total_tokens"]),
        "peak_key": peak,
    }


_RANGES = {
    "30m": (timedelta(minutes=30), 300, "5-minute"),
    "6h": (timedelta(hours=6), 900, "15-minute"),
    "24h": (timedelta(hours=24), 3600, "hourly"),
    "3d": (timedelta(days=3), 10800, "3-hour"),
    "7d": (timedelta(days=7), 21600, "6-hour"),
    "30d": (timedelta(days=30), 86400, "daily"),
    # Lifetime: span and bucket size follow the first recorded event.
    "all": (None, 86400, "daily"),
}
_DAY = 86400
_WEEK = 7 * _DAY
# 1970-01-01 was a Thursday: weekly buckets start on Monday 00:00 (the viewer's).
_MONDAY = 4 * _DAY
_LIFETIME_DAILY_MAX = 120 * _DAY


def _change(current, previous) -> float | None:
    try:
        prev = float(previous or 0)
        cur = float(current or 0)
    except (TypeError, ValueError):
        return None
    if prev == 0:
        return None
    return round(((cur - prev) * 100) / prev, 1)


def _window_filters(
    user_id: int, start: str, end: str, provider: str, all_users: bool, *, subject_id: int | None = None,
    column: str = "e.created_at",
) -> tuple[str, list]:
    """WHERE for one window; column "e.hour" filters usage_rollup_hourly,
    which names its user and provider columns like usage_events."""
    clauses = [f"{column}<?"]
    args: list = [end]
    if start:
        clauses.insert(0, f"{column}>=?")
        args.insert(0, start)
    scope, scope_args = _scope_filters(user_id, provider, all_users, subject_id)
    return " AND ".join(clauses + scope), args + scope_args


def _scope_filters(user_id: int, provider: str, all_users: bool, subject_id: int | None) -> tuple[list, list]:
    clauses, args = [], []
    if not all_users:
        clauses.append("e.user_id=?")
        args.append(subject_id if subject_id is not None else user_id)
    if provider:
        sources = db.usage_sources(provider)
        clauses.append(f"{_PROVIDER_SQL} IN ({','.join('?' * len(sources))})")
        args.extend(sources)
    return clauses, args


# Every writer sets source_type (record_usage falls back to the source's type,
# then 'unknown'; scripts/sql/2026-11-20-usage-rollups.sql backfilled old rows).
_PROVIDER_SQL = "e.source_type"
_TOKENS_SQL = "CASE WHEN e.total_tokens>0 THEN e.total_tokens ELSE e.prompt_tokens+e.output_tokens END"
# A counted request that did not fail and reported no usage has an unknown
# cost even on a priced model (db._price_measures).
_NO_USAGE_SQL = (f"(e.count_request=1 AND e.usage_status='unknown' AND e.request_status<>'failed'"
                 f" AND {_TOKENS_SQL}<=0)")
_PRICED_SQL = f"(e.reported_cost_micros IS NOT NULL OR (e.pricing_known=1 AND NOT {_NO_USAGE_SQL}))"
_EVENT_SUMS = f"""COALESCE(SUM({_TOKENS_SQL}), 0) AS tokens,
                   COALESCE(SUM(e.count_request), 0) AS requests,
                   COALESCE(SUM(e.prompt_tokens), 0) AS prompt,
                   COALESCE(SUM(e.completion_tokens), 0) AS completion,
                   COALESCE(SUM(e.output_tokens), 0) AS output,
                   COALESCE(SUM(e.reasoning_tokens), 0) AS reasoning,
                   COALESCE(SUM(e.cached_tokens), 0) AS cached,
                   COALESCE(SUM(e.cache_write_tokens), 0) AS cache_write,
                   COALESCE(SUM(CASE WHEN e.count_request=1 AND e.request_status='success' THEN 1 ELSE 0 END), 0) AS ok_requests,
                   COALESCE(SUM(CASE WHEN e.count_request=1 AND e.request_status='failed' THEN 1 ELSE 0 END), 0) AS failed,
                   COALESCE(SUM(CASE WHEN e.count_request=1 AND e.request_status='cancelled' THEN 1 ELSE 0 END), 0) AS cancelled,
                   COALESCE(SUM(COALESCE(e.reported_cost_micros, e.estimated_cost_micros, 0)), 0) AS cost,
                   COALESCE(SUM(e.estimated_cost_micros), 0) AS estimated_cost,
                   COALESCE(SUM(CASE WHEN e.count_request=1 AND {_PRICED_SQL} THEN 1 ELSE 0 END), 0) AS priced,
                   COALESCE(SUM(CASE WHEN {_PRICED_SQL} THEN {_TOKENS_SQL} ELSE 0 END), 0) AS priced_tokens,
                   COALESCE(SUM(CASE WHEN ({_TOKENS_SQL}>0 OR {_NO_USAGE_SQL}) AND NOT {_PRICED_SQL}
                                     THEN 1 ELSE 0 END), 0) AS unpriced_events"""
_SUMMARY_KEYS = ("tokens", "requests", "prompt", "completion", "output", "reasoning", "cached", "cache_write",
                 "ok_requests", "failed", "cancelled", "cost", "estimated_cost", "priced", "priced_tokens")
_METRICS = _SUMMARY_KEYS + ("unpriced_events",)


def _event_summary(
    user_id: int, start: str, end: str, provider: str, all_users: bool, *, subject_id: int | None = None,
    model_tokens: dict | None = None, keep=None,
) -> dict:
    """Window totals. With model_tokens, the same scan also fills it with
    tokens per provider and model (one pass instead of two). keep(row) drops
    the rows it says no to."""
    totals = dict.fromkeys(_SUMMARY_KEYS, 0)
    for row in _window_rows(user_id, start, end, provider, all_users, subject_id=subject_id):
        if keep and not keep(row):
            continue
        for key in _SUMMARY_KEYS:
            totals[key] += int(row[key] or 0)
        if model_tokens is not None:
            key = f"{db.usage_provider(row['provider'])}\x1f{row['model']}"
            model_tokens[key] = model_tokens.get(key, 0) + int(row["tokens"] or 0)
    return totals


def _event_rows(
    granule: int, ranges: list[tuple[str, str]], user_id: int, provider: str, all_users: bool,
    *, subject_id: int | None = None,
) -> list:
    """usage_events summed per granule, user, API key, provider and model over
    [start, end) ranges (start "" is unbounded)."""
    times, args = [], []
    for start, end in ranges:
        times.append("(e.created_at>=? AND e.created_at<?)" if start else "e.created_at<?")
        args += [start, end] if start else [end]
    scope, scope_args = _scope_filters(user_id, provider, all_users, subject_id)
    where = " AND ".join([f"({' OR '.join(times)})", *scope])
    return db.fetchall(
        f"""SELECT (CAST(strftime('%s', e.created_at) AS INTEGER) / ?) * ? AS bucket,
                   e.user_id, e.api_key_id,
                   {_PROVIDER_SQL} AS provider,
                   {db.ROLLUP_MODEL_SQL} AS model,
                   {_EVENT_SUMS},
                   MIN(e.created_at) AS first_at,
                   MAX(e.created_at) AS last_at
            FROM usage_events e
            WHERE {where}
            GROUP BY 1, 2, 3, 4, 5""",
        (granule, granule, *args, *scope_args),
    )


def _hour_floor(iso: str) -> str:
    return iso[:13] + ":00:00Z"


def _window_rows(
    user_id: int, start: str, end: str, provider: str, all_users: bool, *, subject_id: int | None = None,
    granule: int = 3600, zone: tzinfo = timezone.utc,
) -> list:
    """The window per UTC hour, user, API key, provider and model: whole hours
    from usage_rollup_hourly, the partial hours at its edges from usage_events.
    Same rows as _event_rows(3600, [(start, end)], ...).

    For fractional offsets the heatmap needs sub-hour precision. Read an
    hour from events only if its rows span multiple local hours. All
    rows for that hour must be replaced together, even across users."""
    first = _hour_floor(start) if start else ""
    if first and first != start:
        first = _iso(datetime.fromisoformat(first.replace("Z", "+00:00")) + timedelta(hours=1))
    last = _hour_floor(end)
    if start and first >= last:
        return list(_event_rows(granule, [(start, end)], user_id, provider, all_users, subject_id=subject_id))
    edges = ([(start, first)] if start and start < first else []) + ([(last, end)] if last < end else [])
    rows = list(_event_rows(granule, edges, user_id, provider, all_users, subject_id=subject_id)) if edges else []
    where, args = _window_filters(user_id, first, last, provider, all_users, subject_id=subject_id, column="e.hour")
    hours = db.fetchall(
        f"""SELECT CAST(strftime('%s', e.hour) AS INTEGER) AS bucket, e.user_id,
                   NULLIF(e.api_key_id, 0) AS api_key_id, e.source_type AS provider, e.model,
                   {", ".join(f"e.{col} AS {col}" for col in db.ROLLUP_SUMS)},
                   e.first_at, e.last_at
            FROM usage_rollup_hourly e
            WHERE {where}""",
        tuple(args),
    )
    if granule == 3600:
        return rows + list(hours)

    def slot(at):
        return (int(at[14:16]) * 60 + int(at[17:19])) // granule * granule

    split, local_hours = set(), {}
    for row in hours:
        hour = int(row["bucket"])
        if not row["first_at"] or not row["last_at"]:
            split.add(hour)
            continue
        for at in (row["first_at"], row["last_at"]):
            local = datetime.fromtimestamp(hour + slot(at), zone).hour
            if local_hours.setdefault(hour, local) != local:
                split.add(hour)
    for row in hours:
        hour = int(row["bucket"])
        if hour not in split:
            rows.append({**row, "bucket": hour + slot(row["first_at"])})
    ranges = [(_iso(datetime.fromtimestamp(hour, timezone.utc)), _iso(datetime.fromtimestamp(hour + 3600, timezone.utc)))
              for hour in sorted(split)]
    for i in range(0, len(ranges), 100):
        rows += _event_rows(granule, ranges[i:i + 100], user_id, provider, all_users, subject_id=subject_id)
    return rows


def _lifetime_rows(
    user_id: int, end: str, provider: str, all_users: bool, *, subject_id: int | None = None, offsets=(0,),
) -> list:
    """_window_rows(user_id, "", end, ...) at whole-hour grain with each of the
    viewer's days summed in SQL. Split at midnight for every offset in the
    window, then date each part at its first hour. Day and week buckets and the first
    bucket fold out of them as out of the hourly rows, without reading every
    hour the rollup holds; the heatmap reads its hours apart (_lifetime_heat).
    Keep Go's hours separate for its time-dependent cache read discount."""
    last = _hour_floor(end)
    rows = list(_event_rows(3600, [(last, end)], user_id, provider, all_users, subject_id=subject_id)) if last < end else []
    where, args = _window_filters(user_id, "", last, provider, all_users, subject_id=subject_id, column="e.hour")
    days = ", ".join(f"CAST(strftime('%s', e.hour) + ? AS INTEGER) / {_DAY}" for _ in offsets)
    rows += db.fetchall(
        f"""SELECT MIN(CAST(strftime('%s', e.hour) AS INTEGER)) AS bucket, e.user_id,
                   NULLIF(e.api_key_id, 0) AS api_key_id, e.source_type AS provider, e.model,
                   {", ".join(f"SUM(e.{col}) AS {col}" for col in db.ROLLUP_SUMS)},
                   MIN(NULLIF(e.first_at, '')) AS first_at, MAX(e.last_at) AS last_at
            FROM usage_rollup_hourly e
            WHERE {where}
            GROUP BY {days},
                     e.user_id, e.api_key_id, e.source_type, e.model,
                     CASE WHEN e.source_type IN ('opencode_go','opencode_go:subscription','opencode_go:paid')
                          THEN e.hour ELSE '' END""",
        (*args, *offsets),
    )
    return rows


def _lifetime_heat(
    user_id: int, end: str, provider: str, all_users: bool, *, subject_id: int | None = None, fold: bool = False,
) -> list:
    """Tokens and requests per UTC hour, provider and model over the lifetime
    window; with fold, per hour of the week (dated at its first hour), all a
    heatmap folded into one week keeps."""
    last = _hour_floor(end)
    rows = list(_event_rows(3600, [(last, end)], user_id, provider, all_users, subject_id=subject_id)) if last < end else []
    where, args = _window_filters(user_id, "", last, provider, all_users, subject_id=subject_id, column="e.hour")
    hour = "CAST(strftime('%s', e.hour) AS INTEGER)"
    slot = f"({hour} - {_MONDAY}) % {_WEEK}" if fold else "e.hour"
    rows += db.fetchall(
        f"""SELECT MIN({hour}) AS bucket, e.source_type AS provider, e.model,
                   SUM(e.tokens) AS tokens, SUM(e.requests) AS requests
            FROM usage_rollup_hourly e
            WHERE {where}
            GROUP BY {slot}, e.source_type, e.model""",
        tuple(args),
    )
    return rows


def _hit_rate(cached: int, prompt: int) -> float | None:
    if not prompt:
        return None
    return round((cached * 100) / prompt, 1)


def _blended(cost: int, tokens: int) -> float | None:
    if not tokens:
        return None
    return cost / tokens


def _token_mix(summary: dict) -> list[dict]:
    prompt = int(summary.get("prompt") or 0)
    cached = min(int(summary.get("cached") or 0), prompt)
    cache_write = min(int(summary.get("cache_write") or 0), max(prompt - cached, 0))
    output = int(summary.get("output") or 0)
    reasoning = min(int(summary.get("reasoning") or 0), output)
    parts = [
        ("uncached", "Uncached input", max(prompt - cached - cache_write, 0)),
        ("cached", "Cached input", cached),
        ("write", "Cache write", cache_write),
        ("visible", "Visible output", max(output - reasoning, 0)),
        ("reasoning", "Reasoning", reasoning),
    ]
    total = sum(v for _, _, v in parts) or 0
    return [
        {
            "id": pid,
            "name": name,
            "tokens": val,
            "share": round((val * 100) / total, 1) if total else 0,
        }
        for pid, name, val in parts
    ]


def _rate(part: int, whole: int) -> float | None:
    return round((part * 100) / whole, 1) if whole else None


def _cache_savings(models: list[dict], go_peak: Counter) -> tuple[int, bool]:
    """Approximate cost avoided by cache reads: cached tokens at (input - cached) base rates.

    Only models with a known cached-input rate count; tiered and long-context
    prices are ignored, so this is an estimate, labelled as such in the UI.
    """
    keys = [(m["provider"], m["name"]) for m in models if m["cached"]]
    if not keys:
        return 0, False
    rows = db.fetchall(
        "SELECT provider, model, origin, input_micros_per_million, cached_input_micros_per_million, cached_input_known "
        "FROM model_prices WHERE provider IN ({}) ".format(",".join("?" * len({k[0] for k in keys}))),
        tuple(sorted({k[0] for k in keys})),
    )
    rates = {(r["provider"], r["model"]): r for r in rows}
    saved = 0
    known = False
    for model in models:
        rate = rates.get((model["provider"], model["name"]))
        if not model["cached"]:
            continue
        # Router catalogs quote one endpoint, not necessarily the one billed.
        # A total charge alone can't recover the cache discount.
        if not rate or not rate["cached_input_known"]:
            continue
        if model["provider"] in ("openrouter", "routerplus") and rate["origin"] != "manual":
            continue
        diff = int(rate["input_micros_per_million"] or 0) - int(rate["cached_input_micros_per_million"] or 0)
        if diff > 0:
            cached = model["cached"]
            if model["provider"] == "opencode_go" and rate["origin"] == "auto":
                cached += go_peak[model["name"]]
            saved += (cached * diff) // 1_000_000
            known = True
    return saved, known


_HEATMAP_MIN = timedelta(days=7)
# Past a month, hourly heatmap cells fold into one week (168 cells) so a
# lifetime payload stays small. Local cells are computed before the UTC fold.
_HEATMAP_FOLD = 31 * _DAY


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _cost_known(item: dict) -> bool:
    return item["priced"] >= item["requests"] and item["requests"] > 0 and not item["unpriced_events"]


# Sums kept per API key and per account (cache hit needs prompt and cached).
_ROW_SUMS = ("tokens", "requests", "failed", "cost", "prompt", "cached")
_MODEL_ROWS = 100


def _bucket_of(epoch: int, size: int, utc_offset: int = 0) -> int:
    offset = (_MONDAY if size == _WEEK else 0) - utc_offset
    return ((epoch - offset) // size) * size + offset


def _cost_per_request(rows: list[dict]) -> float | None:
    # A retry can fall into an earlier bucket than its counted request.
    # Carry attempt-only rows forward within their billing scope, never
    # across accounts, keys or models, or past an unpriced completion.
    pending = {}
    cost = requests = 0
    for row in sorted(rows, key=lambda r: r["bucket"]):
        key = row["user_id"], row["api_key_id"], row["provider"], row["model"]
        extra, unknown = pending.pop(key, (0, False))
        if not row["requests"]:
            pending[key] = extra + row["cost"], unknown or row["unpriced_events"]
        elif not unknown and _cost_known(row):
            cost += extra + row["cost"]
            requests += row["requests"]
    return cost / requests if requests else None


def _local_bucket(epoch: int, size: int, zone: tzinfo, utc_offset: int) -> int:
    if size < _DAY:
        # Fixed-duration bars must use the same origin as the series ticks.
        return _bucket_of(epoch, size, utc_offset)
    local = datetime.fromtimestamp(epoch, zone)
    if size == _WEEK:
        local -= timedelta(days=local.weekday())
    return int(local.replace(hour=0, minute=0, second=0, microsecond=0, fold=0).timestamp())


def _next_bucket(epoch: int, size: int, zone: tzinfo) -> int:
    if size < _DAY:
        return epoch + size
    day = datetime.fromtimestamp(epoch, zone).date() + timedelta(seconds=size)
    return int(datetime.combine(day, datetime.min.time(), zone).timestamp())


_RECENT = 25


def _recent_events(
    user_id: int, start: str, end_dt: datetime, provider: str, all_users: bool, subject_id: int | None,
    show: tuple = (), nano_models: tuple = (),
) -> list:
    """The window's latest events (with show, of those providers only). ORDER
    BY created_at sorts every matching row (no index orders a LONGTEXT), so the
    last hour, day and week are tried first: once a tail holds _RECENT rows,
    they are the window's latest."""
    end = _iso(end_dt)
    for tail in (timedelta(hours=1), timedelta(days=1), timedelta(days=7), None):
        tail_start = start if tail is None else _iso(end_dt - tail)
        if tail is not None and start and tail_start <= start:
            continue
        where, args = _window_filters(user_id, tail_start, end, provider, all_users, subject_id=subject_id)
        if show:
            where += f" AND {_PROVIDER_SQL} IN ({','.join('?' * len(show))})"
            args = [*args, *show]
            # Legacy NanoGPT events predate the per-request lane. Apply the
            # same model filter as the totals before taking the latest 25.
            if nano_models:
                where += f" AND (e.source_type<>'nanogpt' OR e.model IN ({','.join('?' * len(nano_models))}))"
                args.extend(nano_models)
            else:
                where += " AND e.source_type<>'nanogpt'"
        rows = db.fetchall(
            f"""SELECT e.created_at, e.model, e.api_key_id,
                       {_PROVIDER_SQL} AS provider,
                       k.name AS key_name,
                       e.prompt_tokens, e.cached_tokens, e.output_tokens, e.reasoning_tokens, e.total_tokens,
                       COALESCE(e.reported_cost_micros, e.estimated_cost_micros, 0) AS cost,
                       CASE WHEN {_PRICED_SQL} THEN 1 ELSE 0 END AS priced,
                       e.request_status
                FROM usage_events e
                LEFT JOIN api_keys k ON k.id=e.api_key_id
                WHERE {where}
                ORDER BY e.created_at DESC, e.id DESC
                LIMIT {_RECENT}""",
            tuple(args),
        )
        if tail is None or len(rows) == _RECENT:
            return rows


# The window scans of usage_analytics, shared by every request.
_SCANS = ThreadPoolExecutor(max_workers=8, thread_name_prefix="usage-scan")


def _billing(source_type: str, model: str) -> str:
    return db.USAGE_LANES.get(source_type) or registry.billing(source_type, model)


def billing_filter(include_paid: bool):
    """keep(row) for usage rows: None keeps everything; otherwise it keeps
    subscription usage only, dropping paid and free usage (registry.billing)."""
    if include_paid:
        return None
    kinds: dict[tuple[str, str], str] = {}

    def keep(row) -> bool:
        key = (row["provider"], row["model"])
        if key not in kinds:
            kinds[key] = _billing(*key)
        return kinds[key] == "subscription"

    return keep


def usage_analytics(
    user_id: int,
    *,
    range_id: str = "24h",
    provider: str = "",
    all_users: bool = False,
    subject_id: int | None = None,
    include_accounts: bool = False,
    include_paid: bool = True,
) -> dict:
    range_id = range_id if range_id in _RANGES else "24h"
    keep = billing_filter(include_paid)
    duration, bucket_seconds, bucket_label = _RANGES[range_id]
    lifetime = duration is None
    # Stored timestamps have second precision; include events written in the current second.
    end_dt = datetime.now(timezone.utc) + timedelta(seconds=1)
    end = _iso(end_dt)
    start = "" if lifetime else _iso(end_dt - duration)
    zone = display_zone.get()
    utc_offset = int(end_dt.astimezone(zone).utcoffset().total_seconds())
    # The one scan of the window, at hour (or finer) grain: series, models,
    # providers, users, sources and the heatmap all fold out of these rows
    # (lifetime aside: see by_day). Whole hours come from usage_rollup_hourly
    # (see _window_rows).
    # The grain divides the offset too: a +5:30 or +5:45 viewer's midnight
    # falls inside a UTC hour, and _window_rows reads such hours at that grain.
    offsets = {utc_offset}
    if zone.utcoffset(None) is None:
        if lifetime:
            where, args = _window_filters(user_id, "", end, provider, all_users, subject_id=subject_id, column="e.hour")
            first = db.fetchone(f"SELECT MIN(e.hour) AS hour FROM usage_rollup_hourly e WHERE {where}", tuple(args))["hour"]
            days = (end_dt - datetime.fromisoformat(first)).days + 1 if first else 0
        else:
            days = max(duration, _HEATMAP_MIN).days
        offsets.update(int((end_dt - timedelta(days=d)).astimezone(zone).utcoffset().total_seconds())
                       for d in range(1, days + 1))
    hour_grain = math.gcd(3600, *offsets)
    granule = math.gcd(bucket_seconds, hour_grain)
    # A weekday x hour pattern needs a week of history even when the chosen
    # range is shorter, so short ranges scan seven days for the heatmap.
    short = not lifetime and duration < _HEATMAP_MIN
    # Lifetime spans the whole rollup: at whole-hour grain SQL sums each day
    # (_lifetime_rows) and the heatmap reads its hours apart (_lifetime_heat).
    by_day = lifetime and granule == 3600
    prev_model_tokens: dict[str, int] = {}
    if by_day:
        rows_job = _SCANS.submit(_lifetime_rows, user_id, end, provider, all_users, subject_id=subject_id,
                                 offsets=offsets)
    elif granule == 3600 or bucket_seconds > 3600:
        rows_job = _SCANS.submit(_window_rows, user_id, start, end, provider, all_users, subject_id=subject_id,
                                 granule=granule, zone=zone)
    else:
        # Sub-hour buckets (short ranges), or hourly ones a +5:30 viewer's
        # boundaries split every hour of, cannot come out of hourly
        # rollups: those windows read the events.
        rows_job = _SCANS.submit(
            _event_rows, granule, [(start, end)], user_id, provider, all_users, subject_id=subject_id,
        )
    previous_job = None if lifetime else _SCANS.submit(
        _event_summary, user_id, _iso(end_dt - 2 * duration), start, provider, all_users,
        subject_id=subject_id, model_tokens=prev_model_tokens, keep=keep,
    )
    heat_job = None
    if short:
        heat_job = _SCANS.submit(
            _window_rows, user_id, _iso(end_dt - _HEATMAP_MIN), end, provider, all_users, subject_id=subject_id,
            granule=hour_grain, zone=zone,
        )
    recent_args = (user_id, start, end_dt, provider, all_users, subject_id)
    recent_job = _SCANS.submit(_recent_events, *recent_args) if include_paid else None
    rows = [{**{key: row[key] for key in row.keys()}, **{key: int(row[key] or 0) for key in _METRICS}}
            for row in rows_job.result() if not keep or keep(row)]
    if not include_paid:
        show = tuple(s.id for s in registry.specs()
                     if any(group == "subscription" for group, *_ in s.model_groups)
                     or registry.billing(s.id) == "subscription")
        nano_models = tuple({row["model"] for row in rows if row["provider"] == "nanogpt"})
        sub_lanes = (key for key, lane in db.USAGE_LANES.items() if lane == "subscription")
        recent_job = _SCANS.submit(_recent_events, *recent_args, (*show, *sub_lanes), nano_models)
    wait([job for job in (previous_job, heat_job, recent_job) if job is not None])
    previous = previous_job.result() if previous_job else dict.fromkeys(_SUMMARY_KEYS, 0)

    first_at = min((row["first_at"] for row in rows if row["first_at"]), default="")
    if lifetime:
        first_epoch = min((int(row["bucket"]) for row in rows), default=int(end_dt.timestamp()) - _DAY)
        if int(end_dt.timestamp()) - first_epoch > _LIFETIME_DAILY_MAX:
            bucket_seconds, bucket_label = _WEEK, "weekly"
        start_dt = datetime.fromtimestamp(first_epoch, timezone.utc)
        start = first_at or _iso(start_dt)
    else:
        start_dt = end_dt - duration
    span = end_dt - start_dt

    summary = dict.fromkeys(_SUMMARY_KEYS, 0)
    model_totals: dict[str, dict] = {}
    provider_totals: dict[str, dict] = {}
    user_totals: dict[int, dict] = {}
    key_totals: dict = {}
    by_bucket: dict[int, list] = {}
    by_hour: dict[int, list[int]] = {}
    local_activity: dict[tuple[int, int], list[int]] = {}

    def add_activity(at, tokens, requests):
        local = datetime.fromtimestamp(at, zone)
        for cell in (by_hour.setdefault(at - at % 3600, [0, 0]),
                     local_activity.setdefault((local.weekday(), local.hour), [0, 0])):
            cell[0] += tokens
            cell[1] += requests

    billed = {"subscription": 0, "paid": 0, "free": 0}
    cost_per_request = _cost_per_request(rows)
    kinds: dict[tuple[str, str], str] = {}
    go_peak = Counter()
    for item in rows:
        for key in _SUMMARY_KEYS:
            summary[key] += item[key]
        kind = kinds.get((item["provider"], item["model"]))
        if kind is None:
            kind = kinds[(item["provider"], item["model"])] = _billing(item["provider"], item["model"])
        billed[kind] += item["cost"]
        item["provider"] = db.usage_provider(item["provider"])
        granule_at = int(item["bucket"])
        by_bucket.setdefault(_local_bucket(granule_at, bucket_seconds, zone, utc_offset), []).append(item)
        if not (short or by_day):
            add_activity(granule_at, item["tokens"], item["requests"])
        pid = item["provider"]
        if pid == "opencode_go" and item["cached"]:
            from .pricing import go_multiplier

            go_peak[item["model"]] += item["cached"] * (go_multiplier(item["model"], item["first_at"]) - 1)
        model_key = f"{pid}\x1f{item['model']}"
        model_item = model_totals.setdefault(
            model_key,
            {
                "id": model_key,
                "name": item["model"],
                "provider": pid,
                "provider_label": PROVIDER_LABELS.get(pid, pid),
                **{metric: 0 for metric in _METRICS if metric != "estimated_cost"},
            },
        )
        provider_item = provider_totals.setdefault(
            pid,
            {"id": pid, "name": PROVIDER_LABELS.get(pid, pid), "models": set(),
             **{metric: 0 for metric in _METRICS if metric != "estimated_cost"}},
        )
        for metric in _METRICS:
            if metric != "estimated_cost":
                model_item[metric] += item[metric]
                provider_item[metric] += item[metric]
        provider_item["models"].add(item["model"])
        if all_users:
            uid = int(item["user_id"])
            user_item = user_totals.setdefault(uid, {"id": uid, "providers": {}, **dict.fromkeys(_ROW_SUMS, 0)})
            per = user_item["providers"].setdefault(pid, {"id": pid, "name": PROVIDER_LABELS.get(pid, pid), "tokens": 0, "requests": 0, "cost": 0})
            for metric in ("tokens", "requests", "cost"):
                per[metric] += item[metric]
            for metric in _ROW_SUMS:
                user_item[metric] += item[metric]
        # NULL api_key_id is traffic from Fuse itself (dashboard chat, agents, tasks).
        key_item = key_totals.setdefault(item["api_key_id"], {"last_at": "", **dict.fromkeys(_ROW_SUMS, 0)})
        for metric in _ROW_SUMS:
            key_item[metric] += item[metric]
        key_item["last_at"] = max(key_item["last_at"], item["last_at"] or "")

    ranked_models = sorted(model_totals.values(), key=lambda item: (item["tokens"], item["requests"]), reverse=True)
    top_model_keys = [item["id"] for item in ranked_models[:6]]
    top_provider_ids = [pid for pid, _ in sorted(provider_totals.items(), key=lambda kv: (kv[1]["tokens"], kv[1]["requests"]), reverse=True)[:8]]
    table_models = ranked_models[:_MODEL_ROWS]
    spark_models = ranked_models[:15]
    first_bucket = _local_bucket(int(start_dt.timestamp()), bucket_seconds, zone, utc_offset)
    last_bucket = _local_bucket(int(end_dt.timestamp()), bucket_seconds, zone, utc_offset)
    points = []
    model_sparks: dict[str, list[int]] = {item["id"]: [] for item in spark_models}
    bucket = first_bucket
    while bucket <= last_bucket:
        segments = {key: 0 for key in top_model_keys}
        cost_segments = {key: 0 for key in top_model_keys}
        request_segments = {key: 0 for key in top_model_keys}
        other = other_cost = other_requests = 0
        point = {
            "at": _iso(datetime.fromtimestamp(bucket, timezone.utc)),
            "tokens": 0, "requests": 0, "failed": 0, "cancelled": 0, "cost": 0, "prompt": 0, "cached": 0,
            "segments": segments, "cost_segments": cost_segments, "request_segments": request_segments,
            # Top six providers plus "other": [tokens, requests, cost].
            "providers": {},
        }
        bucket_models: dict[str, int] = {}
        for item in by_bucket.get(bucket, ()):
            key = f"{item['provider']}\x1f{item['model']}"
            for metric in ("tokens", "requests", "failed", "cancelled", "cost", "prompt", "cached"):
                point[metric] += item[metric]
            part = point["providers"].setdefault(item["provider"] if item["provider"] in top_provider_ids else "other", [0, 0, 0])
            part[0] += item["tokens"]
            part[1] += item["requests"]
            part[2] += item["cost"]
            bucket_models[key] = bucket_models.get(key, 0) + item["tokens"]
            if key in segments:
                segments[key] += item["tokens"]
                cost_segments[key] += item["cost"]
                request_segments[key] += item["requests"]
            else:
                other += item["tokens"]
                other_cost += item["cost"]
                other_requests += item["requests"]
        if other:
            segments["other"] = other
        if other_cost:
            cost_segments["other"] = other_cost
        if other_requests:
            request_segments["other"] = other_requests
        for key, spark in model_sparks.items():
            spark.append(bucket_models.get(key, 0))
        points.append(point)
        bucket = _next_bucket(bucket, bucket_seconds, zone)

    prev_provider_tokens: dict[str, int] = {}
    for key, tokens in prev_model_tokens.items():
        pid = key.split("\x1f", 1)[0]
        prev_provider_tokens[pid] = prev_provider_tokens.get(pid, 0) + tokens
    for model in ranked_models:
        model["cost_known"] = _cost_known(model)
        prev_tokens = prev_model_tokens.get(model["id"], 0)
        model["token_change"] = _change(model["tokens"], prev_tokens)
        model["is_new"] = bool(not lifetime and model["tokens"] and not prev_tokens)
        model["cache_hit"] = _hit_rate(model["cached"], model["prompt"])
        model["error_rate"] = _rate(model["failed"], model["requests"])
        model["per_million"] = (model["cost"] * 1_000_000 // model["tokens"]) if model["tokens"] and model["cost_known"] else None
        model["per_request"] = model["tokens"] // model["requests"] if model["requests"] else None
    for model in spark_models:
        model["spark"] = model_sparks[model["id"]]
    providers = sorted(provider_totals.values(), key=lambda item: (item["tokens"], item["requests"]), reverse=True)
    for row in providers:
        prev_tokens = prev_provider_tokens.get(row["id"], 0)
        row["models"] = len(row["models"])
        row["token_change"] = _change(row["tokens"], prev_tokens)
        row["is_new"] = bool(not lifetime and row["tokens"] and not prev_tokens)
        row["cache_hit"] = _hit_rate(row["cached"], row["prompt"])
        row["error_rate"] = _rate(row["failed"], row["requests"])
        row["cost_known"] = _cost_known(row)

    emails = (
        {int(row["id"]): row["email"] for row in db.fetchall("SELECT id, email FROM users ORDER BY email")}
        if all_users or include_accounts
        else {}
    )
    users = []
    if all_users:
        for item in sorted(user_totals.values(), key=lambda item: item["tokens"], reverse=True)[:100]:
            item["email"] = emails.get(item["id"]) or f"user {item['id']}"
            item["providers"] = sorted(item["providers"].values(), key=lambda p: p["tokens"], reverse=True)
            users.append(item)
    account_options = [{"id": uid, "email": email or f"user {uid}"} for uid, email in emails.items()] if include_accounts else []
    # provider_usage gains a row for every provider an event records, so it
    # lists the same providers as usage_events without scanning the events.
    available = db.fetchall(
        """SELECT DISTINCT provider FROM (
               SELECT type AS provider FROM sources
               UNION SELECT provider FROM provider_usage
           ) AS available_providers WHERE provider<>'' ORDER BY provider"""
    ) if all_users else db.fetchall(
        "SELECT provider FROM provider_usage WHERE user_id=? AND provider<>'' ORDER BY provider",
        (subject_id if subject_id is not None else user_id,),
    )
    top_keys = sorted(key_totals.items(), key=lambda kv: kv[1]["tokens"], reverse=True)[:10]
    key_ids = [kid for kid, _ in top_keys if kid is not None]
    key_rows = (
        {int(row["id"]): row for row in db.fetchall(
            f"SELECT id, name, prefix FROM api_keys WHERE id IN ({','.join('?' * len(key_ids))})", tuple(key_ids))}
        if key_ids
        else {}
    )
    keys = []
    for kid, item in top_keys:
        meta = key_rows.get(int(kid)) if kid is not None else None
        keys.append({
            "id": int(kid or 0),
            "kind": "chat" if kid is None else "key",
            "name": "Fuse chat & agents" if kid is None else (meta["name"] if meta else "Deleted key"),
            "prefix": (meta["prefix"] if meta else "") or "",
            **item,
        })
    recent = [
        {
            "at": row["created_at"] or "",
            "model": row["model"] or "Unknown",
            "provider": pid or "unknown",
            "provider_label": PROVIDER_LABELS.get(pid, pid or "Unknown"),
            "via": "Fuse chat" if row["api_key_id"] is None else (row["key_name"] or "Deleted key"),
            "via_kind": "chat" if row["api_key_id"] is None else "key",
            "prompt": int(row["prompt_tokens"] or 0),
            "cached": int(row["cached_tokens"] or 0),
            "output": int(row["output_tokens"] or 0),
            "reasoning": int(row["reasoning_tokens"] or 0),
            "tokens": int(row["total_tokens"] or 0),
            "cost": int(row["cost"] or 0),
            "cost_known": bool(row["priced"]),
            "status": row["request_status"] or "success",
        }
        for row in recent_job.result()
        for pid in (db.usage_provider(row["provider"]),)
    ]
    if by_day:
        heat = _lifetime_heat(user_id, end, provider, all_users, subject_id=subject_id,
                              fold=len(offsets) == 1 and span.total_seconds() > _HEATMAP_FOLD)
    else:
        heat = heat_job.result() if heat_job else None
    if heat is not None:
        for row in heat:
            if keep and not keep(row):
                continue
            add_activity(int(row["bucket"]), int(row["tokens"] or 0), int(row["requests"] or 0))
    if span.total_seconds() > _HEATMAP_FOLD:
        week = _bucket_of(int(end_dt.timestamp()), _WEEK)
        folded: dict[int, list[int]] = {}
        for hour, (tokens, requests) in by_hour.items():
            cell = folded.setdefault(week + (hour - _MONDAY) % _WEEK, [0, 0])
            cell[0] += tokens
            cell[1] += requests
        by_hour = folded
    activity = [[hour, tokens, requests] for hour, (tokens, requests) in sorted(by_hour.items())]
    cache_hit = _hit_rate(summary["cached"], summary["prompt"])
    prev_hit = _hit_rate(previous["cached"], previous["prompt"])
    # Rates only describe priced traffic: dividing by unpriced tokens or
    # requests (llama, Ollama, OpenRouter on the user's own key) understates them.
    blended = _blended(summary["cost"], summary["priced_tokens"])
    prev_blended = _blended(previous["cost"], previous["priced_tokens"])
    success = _rate(summary["ok_requests"], summary["requests"])
    prev_success = _rate(previous["ok_requests"], previous["requests"])
    per_request = summary["tokens"] / summary["requests"] if summary["requests"] else None
    prev_per_request = previous["tokens"] / previous["requests"] if previous["requests"] else None
    saved, saved_known = _cache_savings(ranked_models, go_peak)
    peak = max(points, key=lambda point: point["tokens"], default=None)
    return {
        "range": {"id": range_id, "from": start, "to": end, "bucket": bucket_label, "bucket_seconds": bucket_seconds,
                  "first_at": first_at},
        "scope": "all" if all_users else "account",
        "subject_id": subject_id,
        "provider": provider,
        "include_paid": include_paid,
        "provider_options": [
            {"id": row["provider"], "name": PROVIDER_LABELS.get(row["provider"], row["provider"])}
            for row in available
        ],
        "summary": {
            **summary,
            "cost_label": format_usd_micros(summary["cost"]),
            "estimated_cost_label": format_usd_micros(summary["estimated_cost"]),
            # Floored: partly priced traffic never reads as 100%.
            "pricing_coverage": summary["priced"] * 100 // summary["requests"] if summary["requests"] > 0 else 0,
            "subscription_cost": billed["subscription"],
            "paid_cost": billed["paid"],
            "token_change": _change(summary["tokens"], previous["tokens"]),
            "request_change": _change(summary["requests"], previous["requests"]),
            "cost_change": _change(summary["cost"], previous["cost"]),
            "cache_hit": cache_hit,
            "cache_hit_change": round(cache_hit - prev_hit, 1) if cache_hit is not None and prev_hit is not None else None,
            "blended": blended,
            "blended_change": _change(blended, prev_blended) if blended is not None else None,
            "success_rate": success,
            "success_change": round(success - prev_success, 1) if success is not None and prev_success is not None else None,
            "per_request": per_request,
            "per_request_change": _change(per_request, prev_per_request) if per_request is not None else None,
            "cost_per_request": cost_per_request,
            "cache_saved": saved,
            "cache_saved_known": saved_known,
            "peak_at": peak["at"] if peak and peak["tokens"] else None,
            "peak_tokens": peak["tokens"] if peak else 0,
            "models_used": len(ranked_models),
            "keys_used": len(key_totals),
            "empty": not (summary["requests"] or summary["tokens"]),
        },
        "previous": {key: previous[key] for key in ("tokens", "requests", "cost")},
        "mix": _token_mix(summary),
        "series": points,
        "series_providers": [{"id": pid, "name": PROVIDER_LABELS.get(pid, pid)} for pid in top_provider_ids],
        "series_models": [
            {
                "id": key,
                "name": model_totals[key]["name"],
                "provider": model_totals[key]["provider"],
                "provider_label": model_totals[key]["provider_label"],
            }
            for key in top_model_keys
        ],
        "models": table_models,
        "providers": providers,
        "keys": keys,
        "recent": recent,
        "activity": activity,
        "local_activity": [[day, hour, *values] for (day, hour), values in sorted(local_activity.items())],
        "activity_days": max(1, round(span.total_seconds() / _DAY)) if lifetime else max(duration, _HEATMAP_MIN).days,
        "users": users,
        "account_options": account_options,
    }


def _rate_label(micros) -> str:
    value = int(micros or 0)
    return f"${value / 1_000_000:g}" if value else "$0"


_ORIGIN_LABELS = {"openrouter": "OpenRouter", "routerplus": "RouterPlus", "default": "Built-in", "auto": "Auto"}


def pricing_views() -> list[dict]:
    from .pricing import ROUTERPLUS_PRICE_CARDS

    rows = db.fetchall("SELECT * FROM model_prices ORDER BY provider, model")
    out = []
    for row in rows:
        item = dict(row)
        item["input_usd"] = _rate_label(row["input_micros_per_million"])
        item["output_usd"] = _rate_label(row["output_micros_per_million"])
        item["cached_usd"] = _rate_label(row["cached_input_micros_per_million"]) if row["cached_input_known"] else "—"
        item["write_usd"] = _rate_label(row["cache_write_micros_per_million"]) if row["cache_write_known"] else "—"
        item["reasoning_usd"] = _rate_label(row["reasoning_micros_per_million"]) if row["reasoning_known"] else "—"
        tiers = []
        try:
            tiers = [
                t
                for t in json.loads(row["tiers_json"] or "[]")
                if isinstance(t, dict) and int(t.get("min_prompt_tokens") or 0) > 0
            ]
        except (TypeError, ValueError):
            tiers = []
        tiers.sort(key=lambda t: int(t.get("min_prompt_tokens") or 0))
        if tiers:
            parts = []
            for t in tiers:
                thr = f">={'{:,}'.format(int(t['min_prompt_tokens']))}"
                parts.append(
                    f"{thr} in {_rate_label(t.get('input_rate'))} / out {_rate_label(t.get('output_rate'))}"
                )
            item["long_label"] = " / ".join(parts)
        elif row["long_context_threshold"]:
            parts = [
                f">{'{:,}'.format(int(row['long_context_threshold']))}",
                _rate_label(row["long_input_micros_per_million"] or row["input_micros_per_million"]),
                _rate_label(row["long_output_micros_per_million"] or row["output_micros_per_million"]),
            ]
            item["long_label"] = " / ".join(parts)
        else:
            item["long_label"] = "—"
        item["origin_label"] = _ORIGIN_LABELS.get(row["origin"], "Manual")
        item["synced_label"] = format_when(row["synced_at"]) if row["synced_at"] else ""
        item["provider_label"] = PROVIDER_LABELS.get(row["provider"], row["provider"])
        out.append(item)
    # Per-image, per-second and other unit rates aren't token prices.
    saved = db.fetchone("SELECT value FROM schema_meta WHERE key=?", (ROUTERPLUS_PRICE_CARDS,))
    if saved:
        cards = json.loads(saved["value"])
        known = {r["model"] for r in out if r["provider"] == "routerplus"}
        for model, rates in cards["models"].items():
            if model not in known and rates:
                out.append({"provider": "routerplus", "model": model, "provider_label": "RouterPlus",
                            "origin": "routerplus", "origin_label": "RouterPlus", "unit_rates": rates,
                            "synced_label": format_when(cards["synced_at"])})
        out.sort(key=lambda r: (r["provider"], r["model"]))
    return out


_COVERAGE = {"api_equiv": "fuse_api_equiv_micros", "priced": "fuse_priced_events", "unpriced": "fuse_unpriced_events"}


def fuse_coverage(rows) -> dict[int, dict]:
    """fuse_view's API-equivalent cost and priced/unpriced counts for many
    credentials, from their counters (credentials.fuse_*): read off the rows
    when they carry them, else one query. A credential with nothing counted
    is absent."""
    rows = list(rows)
    if rows and not all(column in row.keys() for row in rows for column in _COVERAGE.values()):
        ids = sorted({int(row["id"]) for row in rows})
        rows = db.fetchall(
            f"SELECT id, {', '.join(_COVERAGE.values())} FROM credentials WHERE id IN ({','.join('?' * len(ids))})",
            tuple(ids),
        )
    coverage = {int(row["id"]): {key: int(row[column] or 0) for key, column in _COVERAGE.items()} for row in rows}
    return {cred_id: item for cred_id, item in coverage.items() if any(item.values())}


def user_emails(ids) -> dict[int, str]:
    ids = sorted({int(uid) for uid in ids})
    if not ids:
        return {}
    rows = db.fetchall(f"SELECT id, email FROM users WHERE id IN ({','.join('?' * len(ids))})", tuple(ids))
    return {int(row["id"]): str(row["email"] or "").strip() for row in rows}


def fuse_view(row, *, week: str | None = None, coverage: dict[int, dict] | None = None) -> dict:
    """Lifetime Fuse traffic through a pool credential, plus this ISO week.
    coverage: fuse_coverage() of the page's credentials (else one query)."""
    week = week or db.iso_week_start()
    prompt = int(row["prompt_tokens"] or 0)
    completion = int(row["completion_tokens"] or 0)
    output = int(row["output_tokens"] or 0) or max(completion, int(row["reasoning_tokens"] or 0))
    reasoning = min(int(row["reasoning_tokens"] or 0), output)
    cached = min(int(row["cached_tokens"] or 0), prompt)
    cache_write = min(int(row["cache_write_tokens"] or 0), max(prompt - cached, 0))
    total = int(row["total_tokens"] or 0) or (prompt + output)
    requests = int(row["requests"] or 0)
    this_week = str(row["week_start"] or "") == week
    week_tokens = int(row["week_tokens"] or 0) if this_week else 0
    week_requests = int(row["week_requests"] or 0) if this_week else 0
    has = bool(requests or total)
    coverage = (fuse_coverage([row]) if coverage is None else coverage).get(int(row["id"]))
    api_equiv = int(coverage["api_equiv"] or 0) if coverage else 0
    unpriced = int(coverage["unpriced"] or 0) if coverage else 0
    priced = int(coverage["priced"] or 0) if coverage else 0
    return {
        "prompt_tokens": prompt,
        "uncached_tokens": max(prompt - cached - cache_write, 0),
        "cached_tokens": cached,
        "completion_tokens": completion,
        "output_tokens": output,
        "visible_tokens": max(output - reasoning, 0),
        "reasoning_tokens": reasoning,
        "total_tokens": total,
        "display_tokens": total if total else week_tokens,
        "requests": requests,
        "cost_micros": api_equiv,
        "cost_label": format_usd_micros(api_equiv) if has and (priced or not unpriced) else "",
        "cost_partial": bool(unpriced and priced),
        "cost_unavailable": bool(unpriced and not priced),
        "has": has,
        "week_only": bool(week_tokens and not has),
        "week_tokens": week_tokens,
        "week_requests": week_requests,
        "since": format_when(row["created_at"]),
        "fill": 0,
    }


def hold_view(held_until: str | None, guard: dict | None, last_percent) -> dict | None:
    if not held_until:
        return None
    guard = guard if isinstance(guard, dict) else {}
    return {
        "until": format_when(held_until),
        "from_label": format_pct(guard.get("held_from")),
        "to_label": format_pct(guard.get("held_to")),
        "last_label": format_pct(last_percent),
    }


_WINDOW_KINDS = {"5h": "5-hour", "7d": "Weekly", "month": "Monthly"}


def billing_view(billing: dict | None, last_percent=None, percent=None) -> dict:
    billing = billing if isinstance(billing, dict) else {}
    pct_v = _as_float(percent)
    if pct_v is None:
        pct_v = _as_float(billing.get("credit_usage_percent"))
    if pct_v is None and not billing.get("fetched_at"):
        pct_v = _as_float(last_percent)
    products = []
    for p in billing.get("products") or []:
        if not isinstance(p, dict):
            continue
        raw_name = p.get("product") or p.get("name") or ""
        label = PRODUCT_NAMES.get(raw_name, raw_name) or "Other"
        pp_v = _as_float(p.get("usage_percent"))
        if pp_v is None:
            continue
        products.append({"name": label, "percent": pp_v, "percent_label": format_pct(pp_v)})
    # Every limit the provider reports (5-hour, weekly, per-model weekly…);
    # providers without windows (Grok, Cursor) list per-product meters.
    limits = []
    for w in [*(billing.get("windows") or []), *(billing.get("model_windows") or [])]:
        w_pct = _as_float(w.get("percent", w.get("usage_percent"))) if isinstance(w, dict) else None
        if w_pct is None:
            continue
        limits.append({
            "name": str(w.get("label") or w.get("name") or _WINDOW_KINDS.get(w.get("kind"), "Usage")),
            "percent_label": format_pct(w_pct),
            "meter": max(0, min(100, int(round(w_pct)))),
            "resets": format_when(w.get("resets_at") or w.get("reset_at")),
        })
    if not limits:
        limits = [
            {"name": p["name"], "percent_label": p["percent_label"], "meter": max(0, min(100, int(round(p["percent"])))), "resets": ""}
            for p in products
        ]
    money = []
    prepaid = int(billing.get("prepaid_cents") or 0)
    od_used = int(billing.get("on_demand_used_cents") or 0)
    od_cap = int(billing.get("on_demand_cap_cents") or 0)
    used = int(billing.get("used_cents") or 0)
    if prepaid:
        money.append({"label": "Prepaid", "text": format_usd_cents(prepaid)})
    if od_used or od_cap:
        text = format_usd_cents(od_used)
        if od_cap:
            text += " / " + format_usd_cents(od_cap)
        money.append({"label": "On-demand", "text": text})
    if used and billing.get("credit_usage_percent") is None:
        money.append({"label": "Used", "text": format_usd_cents(used)})
    available = pct_v is not None
    meter = max(0, min(100, int(round(pct_v)))) if available else 0
    fetched = bool(billing.get("fetched_at"))
    return {
        "available": available,
        "percent": pct_v,
        "percent_label": format_pct(pct_v) or "—",
        "meter": meter,
        "period": period_label(billing.get("period_type")),
        "period_start": format_when(billing.get("period_start")),
        "period_end": format_when(billing.get("period_end")),
        "products": products,
        "limits": limits,
        "money": money,
        "plan_label": plan_type_label(billing.get("plan_type")),
        "unified": bool(billing.get("unified")),
        "fetched": fetched,
        "fetched_at": format_when(billing.get("fetched_at")),
        "checked_at": format_when(billing.get("checked_at")),
        "error": billing.get("last_error") or "",
    }


def _empty_pool_meter(count_label: str) -> dict:
    return {
        "available": False,
        "percent": None,
        "percent_label": "—",
        "meter": 0,
        "n": 0,
        "busy": 0,
        "count_label": count_label,
    }


def pool_meter(percents: list[float], *, plans: list[str] | None = None) -> dict:
    """Unweighted mean of routing percents. Empty list is no reading, not 0%."""
    if not percents:
        return _empty_pool_meter("No plans")
    mean = sum(percents) / len(percents)
    n = len(percents)
    busy = sum(1 for p in percents if p >= USAGE_BUSY)
    labels = [plan_type_label(p) for p in (plans or [])[:n]]
    labels = [label for label in labels if label]
    counts = Counter(labels)
    if labels and sum(counts.values()) == n:
        order = list(dict.fromkeys(labels))
        count_label = ", ".join(f"{counts[name]} {name}" for name in order)
    else:
        count_label = f"{n} plan" if n == 1 else f"{n} plans"
    if busy:
        count_label += f", {busy} at cap"
    return {
        "available": True,
        "percent": mean,
        "percent_label": format_pct(mean) or "0%",
        "meter": max(0, min(100, int(round(mean)))),
        "n": n,
        "busy": busy,
        "count_label": count_label,
    }


def _finish_pool_meter(percents: list[float], plans: list[str], unread: int) -> dict:
    if percents:
        meter = pool_meter(percents, plans=plans)
        # The mean covers measured plans only; say how many it left out, or
        # "2 Go" reads as the whole pool when two Free plans had no reading.
        if unread:
            meter["count_label"] += f", {unread} no reading"
        return meter
    if unread:
        return _empty_pool_meter("No reading yet")
    return _empty_pool_meter("No plans")


def _held_from(row, is_held, owner_id: int | None) -> bool:
    """An off-site hold withholds an account from everyone but its owner."""
    if owner_id is not None and row["donated_by"] == owner_id:
        return False
    return is_held(row)


def grok_pool_meter(rows, *, owner_id: int | None = None) -> dict:
    percents: list[float] = []
    unread = 0
    for row in rows:
        if row["disabled"]:
            continue
        extra = accounts.cred_extra(row)
        if _held_from(row, grok_mod.is_held, owner_id) or not grok_mod.credential_is_authed(row, extra):
            continue
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        if not grok_mod.billing_has_subscription(billing):
            continue
        pct = grok_usage_percent(row, extra)
        if pct is None:
            unread += 1
            continue
        percents.append(pct)
    return _finish_pool_meter(percents, [], unread)


def devin_pool_meter(rows) -> dict:
    from .sources import devin as devin_mod

    percents: list[float] = []
    plans: list[str] = []
    unread = 0
    for row in rows:
        if row["disabled"]:
            continue
        extra = accounts.cred_extra(row)
        if not devin_mod.credential_is_authed(row, extra):
            continue
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        if not devin_mod.billing_has_subscription(billing):
            unread += 1
            continue
        pct = _as_float(billing.get("credit_usage_percent"))
        if pct is None:
            unread += 1
            continue
        percents.append(pct)
        plans.append(str(billing.get("plan_type") or "Pro"))
    return _finish_pool_meter(percents, plans, unread)


def kimi_pool_meter(rows, *, owner_id: int | None = None) -> dict:
    percents: list[float] = []
    plans: list[str] = []
    unread = 0
    for row in rows:
        if row["disabled"]:
            continue
        extra = accounts.cred_extra(row)
        if _held_from(row, kimi_mod.is_held, owner_id) or not kimi_mod.credential_is_authed(row, extra):
            continue
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        if not kimi_mod.billing_has_subscription(billing):
            unread += 1
            continue
        pct = kimi_usage_percent(extra)
        if pct is None:
            unread += 1
            continue
        percents.append(pct)
        plans.append(str(billing.get("plan_type") or extra.get("plan_type") or ""))
    return _finish_pool_meter(percents, plans, unread)


def antigravity_pool_meter(rows, *, owner_id: int | None = None) -> dict:
    percents: list[float] = []
    plans: list[str] = []
    unread = 0
    for row in rows:
        if row["disabled"]:
            continue
        extra = accounts.cred_extra(row)
        if _held_from(row, antigravity_mod.is_held, owner_id) or not antigravity_mod.credential_is_authed(row, extra):
            continue
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        pct = _as_float(billing.get("credit_usage_percent"))
        if pct is None:
            for win in billing.get("windows") or []:
                if isinstance(win, dict):
                    pct = _as_float(win.get("percent"))
                    if pct is not None:
                        break
        if pct is None:
            unread += 1
            continue
        percents.append(pct)
        plans.append(str(billing.get("plan_type") or extra.get("plan_type") or "Antigravity"))
    return _finish_pool_meter(percents, plans, unread)


def claude_pool_meter(rows, *, owner_id: int | None = None) -> dict:
    percents: list[float] = []
    plans: list[str] = []
    unread = 0
    for row in rows:
        if row["disabled"]:
            continue
        extra = accounts.cred_extra(row)
        if _held_from(row, claude_mod.is_held, owner_id) or not claude_mod.credential_is_authed(row, extra):
            continue
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        if not claude_mod.billing_has_subscription(billing):
            unread += 1
            continue
        pct = _as_float(billing.get("credit_usage_percent"))
        if pct is None:
            for win in billing.get("windows") or []:
                if isinstance(win, dict):
                    pct = _as_float(win.get("percent"))
                    if pct is not None:
                        break
        if pct is None:
            unread += 1
            continue
        percents.append(pct)
        # Only measured accounts: pool_meter pairs plans with readings by index.
        plans.append(str(billing.get("plan_type") or extra.get("subscription_type") or "Claude"))
    return _finish_pool_meter(percents, plans, unread)


def cursor_pool_meter(rows, *, owner_id: int | None = None) -> dict:
    percents: list[float] = []
    plans: list[str] = []
    unread = 0
    for row in rows:
        if row["disabled"]:
            continue
        extra = accounts.cred_extra(row)
        if _held_from(row, cursor_mod.is_held, owner_id) or not cursor_mod.credential_is_authed(row, extra):
            continue
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        pct = kimi_usage_percent(extra) if cursor_mod.billing_has_subscription(billing) else None
        if pct is None:
            unread += 1
            continue
        percents.append(pct)
        plans.append(str(billing.get("plan_type") or ""))
    return _finish_pool_meter(percents, plans, unread)


def nanogpt_pool_meter(rows, *, owner_id: int | None = None) -> dict:
    percents: list[float] = []
    plans: list[str] = []
    unread = 0
    for row in rows:
        if row["disabled"]:
            continue
        extra = accounts.cred_extra(row)
        if _held_from(row, nanogpt_mod.is_held, owner_id) or not nanogpt_mod.credential_is_authed(row, extra):
            continue
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        if not nanogpt_mod.billing_has_subscription(billing):
            continue
        pct = kimi_usage_percent(extra)
        if pct is None:
            unread += 1
            continue
        percents.append(pct)
        plans.append("Subscription")
    return _finish_pool_meter(percents, plans, unread)


def refuseless_pool_meter(rows, *, owner_id: int | None = None) -> dict:
    """Pay-as-you-go: the credits left on the caller's own keys (another
    user's balance is theirs), and how many shared keys back them up."""
    total = None
    mine = unread = shared = 0
    for row in rows:
        if row["disabled"]:
            continue
        extra = accounts.cred_extra(row)
        if not refuseless_mod.credential_is_authed(row, extra):
            continue
        if owner_id is None or row["donated_by"] != owner_id:
            shared += 1
            continue
        mine += 1
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        available = _as_float(billing.get("available"))
        if available is None:
            unread += 1
            continue
        total = (total or 0.0) + max(available, 0.0)
    if not mine:
        return _empty_pool_meter(f"{shared} shared key{'s' if shared != 1 else ''}" if shared else "No keys")
    if total is None:
        return _empty_pool_meter("No reading yet")
    count = f"{mine} key{'s' if mine != 1 else ''}"
    if shared:
        count += f", {shared} shared"
    if unread:
        count += f", {unread} no reading"
    return {
        "available": True,
        "percent": None,
        "percent_label": format_usd_cents(int(round(total * 100))),
        "meter": 0 if total > 0 else 100,
        "n": mine,
        "busy": 0 if total > 0 else mine,
        "count_label": count,
    }


def mimo_pool_meter(rows, *, owner_id: int | None = None) -> dict:
    percents: list[float] = []
    plans: list[str] = []
    unread = 0
    for row in rows:
        if row["disabled"]:
            continue
        extra = accounts.cred_extra(row)
        if _held_from(row, mimo_mod.is_held, owner_id) or not mimo_mod.credential_is_authed(row, extra):
            continue
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        if not mimo_mod.billing_has_subscription(billing):
            unread += 1
            continue
        pct = mimo_usage_percent(extra)
        if pct is None:
            unread += 1
            continue
        percents.append(pct)
        plans.append(str(billing.get("plan_type") or "Token Plan"))
    return _finish_pool_meter(percents, plans, unread)


def zai_pool_meter(rows, *, owner_id: int | None = None) -> dict:
    percents: list[float] = []
    plans: list[str] = []
    unread = 0
    for row in rows:
        if row["disabled"]:
            continue
        extra = accounts.cred_extra(row)
        if _held_from(row, zai_mod.is_held, owner_id) or not zai_mod.credential_is_authed(row, extra):
            continue
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        if not zai_mod.billing_has_subscription(billing):
            continue
        pct = zai_usage_percent(extra)
        if pct is None:
            unread += 1
            continue
        percents.append(pct)
        plans.append(str(billing.get("plan_type") or ""))
    return _finish_pool_meter(percents, plans, unread)


def chatgpt_pool_meters(rows) -> tuple[dict, dict]:
    paid_pcts: list[float] = []
    paid_plans: list[str] = []
    free_pcts: list[float] = []
    free_plans: list[str] = []
    paid_unread = 0
    free_unread = 0
    for row in rows:
        if row["disabled"]:
            continue
        extra = accounts.cred_extra(row)
        if not chatgpt_mod.credential_is_authed(row, extra):
            continue
        plan = chatgpt_plan_type(extra)
        pct = chatgpt_usage_percent(extra)
        free = plan in CHATGPT_FREE_PLANS
        if pct is None:
            if free:
                free_unread += 1
            else:
                paid_unread += 1
            continue
        if free:
            free_pcts.append(pct)
            free_plans.append(plan)
        else:
            paid_pcts.append(pct)
            paid_plans.append(plan)
    return (
        _finish_pool_meter(paid_pcts, paid_plans, paid_unread),
        _finish_pool_meter(free_pcts, free_plans, free_unread),
    )
