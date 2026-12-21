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

import json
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
    if isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def epoch(value) -> int | None:
    """A reset time as Unix seconds: epoch seconds or ms, or an ISO string."""
    n = num(value)
    if n is not None:
        seconds = int(n / 1000 if n >= 1e12 else n)
        return seconds if 0 < seconds <= 253402300799 else None  # through year 9999
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return int((when if when.tzinfo else when.replace(tzinfo=timezone.utc)).timestamp())


def _slug(text, limit: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(text or "").lower()).strip("_")[:limit]


def _short(seconds) -> str | None:
    s = num(seconds) or 0
    if s < 1:
        return None
    # Codex's display labels are approximate. A fortnight isn't a week.
    for unit, suffix in ((86400, "d"), (3600, "h"), (60, "m"), (1, "s")):
        if not s % unit:
            return f"{int(s / unit)}{suffix}"
    return None


def _span_key(win: dict) -> str | None:
    short = _short(win.get("seconds") or win.get("window_seconds"))
    if short:
        return short
    for field in ("id", "kind", "window", "name", "label"):
        raw = str(win.get(field) or "").strip().lower()
        if raw in _NAMED:
            return _NAMED[raw]
        if field == "id" and raw.startswith("seven_day_"):
            return "7d"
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
    if short == "30d":
        # Keep the meter key stable while measuring the actual billing month.
        start, end = epoch(win.get("starts_at")), epoch(win.get("resets_at"))
        if start and end and end > start:
            return end - start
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
        if cap is not None and cap > 0:
            entry["cap"] = cap
            if used is not None:
                entry["used"] = used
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
            # ChatGPT appends the window label to a name of up to 40 chars.
            # Keep that suffix even if only one of the limits was returned.
            name = win.get("id") or win.get("name") or win.get("label")
            if not win.get("id") and short and win.get("seconds"):
                model, _, label = str(name or "").rpartition(" ")
                if model and label.lower() in _NAMED and _NAMED[label.lower()] != short:
                    name = f"{model} {short}"
            name = _slug(name, 62)
            if name:
                add(win, "m:" + name, _span(win, short))
    # ChatGPT reports a synthetic 0% summary when it has no rate windows.
    # Only providers without a window list have a separate plan-wide meter.
    if not out and "windows" not in reading and num(reading.get("credit_usage_percent")) is not None:
        start, end = epoch(reading.get("period_start")), epoch(reading.get("period_end"))
        span = end - start if start and end and end > start else _span({}, _span_key({"label": reading.get("period_type")}))
        add({"percent": reading["credit_usage_percent"], "resets_at": reading.get("period_end")}, "plan", span)
    return out


def observations(rows):
    """Valid reads in time order, with the meters whose prior run ended.
    A missing meter can be a partial reply. Require a second valid omission;
    a reported change of capacity, on the other hand, is immediate."""
    caps = {}
    missing = set()
    for row in rows:
        try:
            raw = json.loads(row["windows"])
        except (TypeError, ValueError):
            continue
        if not isinstance(raw, list):
            continue
        seen = {w["k"]: w for w in raw if isinstance(w, dict) and isinstance(w.get("k"), str)
                and w["k"] and num(w.get("pct")) is not None}
        if not seen:
            continue  # No successful meter read (e.g. a profile only).
        ended = missing - seen.keys()
        for k in ended:
            del caps[k]
        missing = caps.keys() - seen.keys()
        for k, win in seen.items():
            cap = num(win.get("cap"))
            if cap and cap > 0:
                if caps.get(k) and caps[k] != cap:
                    ended.add(k)
                caps[k] = cap
            else:
                caps.setdefault(k, None)
        yield row, seen, ended


def current_keys(rows) -> dict[str, str]:
    """First read of each still-present meter at its current capacity."""
    starts = {}
    for row, seen, ended in observations(rows):
        for k in ended:
            starts.pop(k, None)
        for k in seen:
            starts.setdefault(k, row["taken_at"])
    return starts


def detected_plan(reading: dict) -> str:
    """The plan name the provider reports, lower case. Claude names Max 5x
    and Max 20x (Ultra) only in its rate limit tier; Antigravity names both
    Ultra tiers "Google AI Ultra", so its tier id (g1-ultra-lite-tier,
    g1-ultra-tier) names the plan."""
    plan = str(reading.get("tier_id") or reading.get("plan_type") or reading.get("tier") or "").strip().lower()
    multiple = re.search(r"(?:^|_)max_(\d+)x(?:_|$)", str(reading.get("rate_limit_tier") or "").lower())
    if multiple:
        plan = f"max_{multiple.group(1)}x"
    # A provider display name is the profile parser's fallback, not a tier.
    return "" if plan in ("claude", "antigravity") else plan[:64]


_BASE = re.compile(r"\d+[smhd]|plan")


def split_key(k: str) -> tuple[str, str]:
    """A window key's metered group and limit: "gemini:7d" is Gemini's weekly
    limit, "7d:<label>" (normalize's name for a repeated key) a second weekly
    limit on the account's own meter."""
    head, _, tail = k.rpartition(":")
    if head and not _BASE.fullmatch(tail):
        group, _, base = head.rpartition(":")
        if _BASE.fullmatch(base):
            return group, base
    return head, tail


_ALIASES = {
    "google ai pro": "g1-pro-tier", "google ai plus": "g1-plus-tier",
    "pro plus": "pro_plus", "pro+": "pro_plus",
    "supergrok lite": "lite", "supergrok plus": "super", "supergrok ultra": "ultra",
    "supergrok heavy": "heavy", "premium": "supergrok",
}


def same_plan(a: str, b: str) -> bool:
    """Two reported plan names for one plan: equal, either unknown, or one a
    finer name of the other ("max" then "max_5x"). "pro" then "promax" is an
    upgrade."""
    if not a or not b or a == b:
        return True
    a, b = a.strip().lower(), b.strip().lower()
    # Never infer which Ultra tier a generic Google AI Ultra name means.
    if _ALIASES.get(a, a) == _ALIASES.get(b, b):
        return True
    # An underscore isn't evidence of a refinement (Cursor Pro vs Pro+).
    return "max" in (a, b) and bool(re.fullmatch(r"max_\d+x", b if a == "max" else a))
