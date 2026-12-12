"""A quota reading's limits as plan_usage keeps them.

Every provider stores its last usage read in its own shape (credential
`extra.billing`, or `extra.plan_usage` for API-key plans). normalize() turns
one into a list of windows with a stable key per limit ("5h", "7d",
"gemini:5h", "seven_day_overage_included", "m:seven_day_fable", "plan"), its
span in seconds, the percent used at full precision, when it resets (Unix
seconds) and, where the provider counts them (Z.AI credits), the units used
and the limit.
"""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone

SPANS = {"5h": 5 * 3600, "1d": 86400, "7d": 7 * 86400, "30d": 30 * 86400}
# Ids, kinds and names providers send instead of a span.
_NAMED = {
    "five_hour": "5h", "5h": "5h", "5-hour": "5h", "rolling": "5h",
    "seven_day": "7d", "7d": "7d", "weekly": "7d",
    "daily": "1d", "month": "30d", "monthly": "30d",
}


def num(value) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def epoch(value) -> int | None:
    """A reset time as Unix seconds: epoch seconds or ms, or an ISO string."""
    n = num(value)
    if n is not None:
        return int(n / 1000 if n > 1e12 else n) if n > 0 else None
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp())


def _slug(text) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")[:40]


def _short(seconds) -> str | None:
    s = num(seconds) or 0
    if s <= 0:
        return None
    if s < 86400:
        return f"{max(1, round(s / 3600))}h"
    if s < 7 * 86400:
        return f"{round(s / 86400)}d"
    return "7d" if s < 28 * 86400 else "30d"


def _span_key(win: dict) -> str | None:
    short = _short(win.get("seconds") or win.get("window_seconds"))
    if short:
        return short
    for field in ("id", "kind", "window", "name", "label"):
        raw = str(win.get(field) or "").strip().lower()
        if raw in _NAMED:
            return _NAMED[raw]
    label = str(win.get("label") or win.get("name") or "").lower()
    hours = re.search(r"(\d+)\s*-?\s*h", label)
    if hours:
        return f"{hours.group(1)}h"
    for word, short in (("week", "7d"), ("month", "30d"), ("day", "1d")):
        if word in label:
            return short
    return None


def _span(win: dict, short: str | None) -> int | None:
    seconds = num(win.get("seconds") or win.get("window_seconds"))
    if seconds and seconds > 0:
        return int(seconds)
    if short in SPANS:
        return SPANS[short]
    hours = re.fullmatch(r"(\d+)h", short or "")
    return int(hours.group(1)) * 3600 if hours else None


def normalize(reading: dict) -> list[dict]:
    """The reading's windows: [{k, span, pct, reset, used?, cap?}]."""
    out: list[dict] = []
    seen: set[str] = set()

    def add(win: dict, key: str, span: int | None) -> None:
        pct = num(win.get("percent", win.get("usage_percent")))
        if pct is None or not key:
            return
        if key in seen:
            key = f"{key}:{_slug(win.get('label') or win.get('name')) or len(seen)}"
            if key in seen:
                return
        seen.add(key)
        entry = {"k": key[:64], "span": span, "pct": round(max(0.0, min(100.0, pct)), 3),
                 "reset": epoch(win.get("resets_at") or win.get("reset_at"))}
        used, cap = num(win.get("used")), num(win.get("cap"))
        if used is not None and cap:
            entry.update(used=used, cap=cap)
        out.append(entry)

    for win in reading.get("windows") or []:
        if not isinstance(win, dict):
            continue
        short = _span_key(win)
        ident = str(win.get("id") or "").strip().lower()
        if win.get("group"):
            key = f"{_slug(win['group'])}:{short or _slug(win.get('window'))}"
        elif ident and ident not in _NAMED and not win.get("window"):
            key = _slug(ident)
        else:
            key = short or _slug(win.get("label") or win.get("name"))
        add(win, key, _span(win, short))
    for win in reading.get("model_windows") or []:
        if isinstance(win, dict):
            short = _span_key(win)
            add(win, "m:" + _slug(win.get("id") or win.get("name") or win.get("label")), _span(win, short))
    if not out and num(reading.get("credit_usage_percent")) is not None:
        start, end = epoch(reading.get("period_start")), epoch(reading.get("period_end"))
        span = end - start if start and end and end > start else _span({}, _span_key({"label": reading.get("period_type")}))
        add({"percent": reading["credit_usage_percent"], "resets_at": reading.get("period_end")}, "plan", span)
    return out


def detected_plan(reading: dict) -> str:
    """The plan name the provider reports, lower case. Claude names Max 5x
    and Max 20x (Ultra) only in its rate limit tier; Antigravity names both
    Ultra tiers "Google AI Ultra", so its tier id (g1-ultra-lite-tier,
    g1-ultra-tier) names the plan."""
    plan = str(reading.get("tier_id") or reading.get("plan_type") or reading.get("tier") or "").strip().lower()
    multiple = re.search(r"max_(\d+)x", str(reading.get("rate_limit_tier") or "").lower())
    if multiple:
        plan = f"max_{multiple.group(1)}x"
    return plan[:64]


def same_plan(a: str, b: str) -> bool:
    """Two reported plan names for one plan: equal, either unknown, or one a
    finer name of the other ("max" then "max_5x"). "pro" then "promax" is an
    upgrade."""
    return not a or not b or a == b or a.startswith(b + "_") or b.startswith(a + "_")
