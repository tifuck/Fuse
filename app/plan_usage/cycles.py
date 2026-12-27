"""Measured plan capacity: quota readings joined with the Fuse usage that
moved them, one `quota_cycles` row per window cycle of an account.

A fixed window (Claude's weekly, ChatGPT's 5-hour) is 0% at its start, which
is its reset minus its span, so a cycle runs from there to its last reading.
A rolling window (Z.AI's and Kimi's 5-hour: each unit comes back a span
after it was used) is measured only from a reading at about 0%, for one span:
nothing used inside that stretch can have expired yet.

A rise with no Fuse traffic behind it is use elsewhere: it is left out of
the cycle's clean percent and the rest still counts. A stretch with Fuse
traffic is credited to Fuse whole, so an account used both ways at once reads
a little low. Use that falls back before its window's reset (a reset card, or an upgrade's
larger limit) ends the cycle at the last reading before the fall, and a new
one starts at the first reading after it, keyed by when it began; a new plan
name does the same. Both stay measurable; only the stretch between those two
readings is lost; a small fall short of zero is noise. A reset the provider
grants can also move the reset time: ChatGPT's starts a full span from then.
A new window that began before the old one was due, after its last reading,
is that kind of reset too, measured from 0% at its start. Either way the
cycle keeps the percent the reset gave back (reset_pct), so the Plans page
can count that quota as a bonus rather than part of the plan. A cycle is clean, and counts toward capacity, when its percent
never fell without a reset, its plan did not change (a finer name for the
same plan, "max" then "max_5x", is no change), at most MAX_UNMETERED of its
requests lack token counts (failed or cancelled requests still spend quota)
and some of its usage has a price. A stretch with unpriced usage (a model
released today) is left out, like use elsewhere, and the rest counts.
Usage after a window hits 100% is left out: it is blocked or billed as
overage. So is the stretch in which it got there, once half the window is
measured: requests running at that moment finish past the limit. Usage while
another of the account's windows is full is not the plan's either, unless this
window still moves.

Costs and tokens are counted at the plan's standard rate (rules.py): usage in
a 2x offer counts half, Z.AI's peak hours double. cost_total stays what the
usage cost, and cost_offer is the part an offer covered.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import NamedTuple

from .. import db
from . import changes, rules
from .windows import _slug, normalize, observations, same_plan, split_key

logger = logging.getLogger(__name__)

OFFSITE_PCT = 2.0
# A fall to zero or by more than this many points before the reset starts a
# new cycle; a smaller dip is noise (Google's percent wobbles down by up to ~1.7
# points between reads with no reset, seen on prod 2026-12-12).
NOISE_PCT = 2.0
# Antigravity meters Gemini and the partner models (Claude, GPT) in separate
# groups: each group's cycles count only its own models' usage.
GROUP_MODELS = {
    ("antigravity", "gemini"): lambda model: "gemini" in model,
    ("antigravity", "claude_gpt"): lambda model: "gemini" not in model,
}
CAPPED = 99.5
MAX_UNMETERED = 0.05
MIXED_BILLING = ("nanogpt", "opencode_go", "lyber")
SAME_RESET = 120
# A cycle's day is measured on its own once it moved this many points: most
# providers round to whole percents, so a smaller step says little.
PART_PCT = 10.0
KEEP_DAYS = 180
PRICES_KEY = "plan_usage_prices_at"
RETRY_KEY = "plan_usage_retry"
REBUILD_PREFIX = "plan-rebuild:"
_UPSERT = "INSERT INTO schema_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value"
# Legacy events have no routing lane. A positive NanoGPT bill still
# identifies paid usage, even if today's catalog includes that model.
PLAN_USAGE = ("(source_type NOT IN ('nanogpt:paid','opencode_go:paid','routerplus','routerplus:paid') "
              "AND (source_type <> 'nanogpt' OR COALESCE(reported_cost_micros, 0)=0))")
# Pass events carry the fixed allowance debit even before the first price sync.
PASS_VALUE = "(source_type='routerplus:subscription' AND reported_cost_micros IS NOT NULL)"
# Go reports the request's list price, including off-peak discounts that a
# generic auto price misses. An explicit price still wins.
PLAN_COST = f"""CASE WHEN {PASS_VALUE} THEN reported_cost_micros
               WHEN source_type IN ('opencode_go','opencode_go:subscription')
                    AND pricing_known=1 AND reported_cost_micros>0
                    AND EXISTS (SELECT 1 FROM model_prices p WHERE p.provider='opencode_go'
                                AND p.model=usage_events.model AND p.origin='auto')
               THEN reported_cost_micros ELSE estimated_cost_micros END"""
_FMT = "%Y-%m-%dT%H:%M:%SZ"
_last_id = 0
# Rebuilt with the first pass after a restart. A split cycle's stored
# reset_at can be a synthetic key, not the deadline that closes it.
_close_at: dict[int, float] = {}


class Point(NamedTuple):
    t: float
    pct: float
    reset: int | None
    used: float | None
    invokes: int | None
    busy: int
    plan: str
    span: int | None


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).strftime(_FMT)


def ts(value: str) -> float:
    return datetime.strptime(str(value)[:20], _FMT).replace(tzinfo=timezone.utc).timestamp()


@dataclass
class Run:
    points: list[Point] = field(default_factory=list)
    span: int | None = None
    end: float | None = None


def _series(rows) -> dict[str, list[Run]]:
    series: dict[str, list[Run]] = {}
    previous = None
    for row, seen, ended in observations(rows):
        t = ts(row["taken_at"])
        for k in ended:
            # A confirmed omission dates to the first missing read.
            series[k][-1].end = t if k in seen else previous
        for k, win in seen.items():
            runs = series.setdefault(k, [])
            if not runs or runs[-1].end is not None:
                runs.append(Run())
            run = runs[-1]
            if win.get("span"):
                run.span = int(win["span"])
            run.points.append(Point(t, float(win["pct"]), win.get("reset"), win.get("used"),
                                    int(row["invokes"] or 0), int(row["busy"] or 0), row["plan"] or "", win.get("span")))
        previous = t
    return series


def _fell(before: float, after: float) -> bool:
    return before - after > NOISE_PCT or (before > 0 and after == 0)


def restarted(before: dict, after: dict, now: float) -> bool:
    """Between two usage reads, a window whose use fell or that started over
    before its reset was due: a reset card, or a plan change (an upgrade's
    larger limit). A provider that reads the plan apart from usage reads it
    again then, so the change dates from this read."""
    old = {w["k"]: w for w in normalize(before)}
    for win in normalize(after):
        prev = old.get(win["k"])
        if prev is None or not prev["reset"] or prev["reset"] <= now:
            continue
        if _fell(prev["pct"], win["pct"]) or (prev["pct"] and win["reset"] and abs(win["reset"] - prev["reset"]) > SAME_RESET):
            return True
    return False


def _drifts(points: list[Point]) -> bool:
    """Resets that keep moving before they are reached: a rolling window.
    One early reset (Google resets before the stated time) is not."""
    active = moved = clock = 0
    for a, b in zip(points, points[1:]):
        if not (a.reset and b.reset and a.pct and b.pct) or b.t >= a.reset - 60 or _fell(a.pct, b.pct):
            continue
        # Repeated grants can advance several fixed deadlines in one day.
        # Unlike a rolling clock, each opens a fresh window between polls.
        if b.span and a.t < b.reset - b.span < b.t:
            continue
        active += 1
        if abs(b.reset - a.reset) > SAME_RESET:
            moved += 1
            if b.span and b.reset - b.span == b.t and a.reset - b.span == a.t:
                clock += 1
    return (moved >= 3 or clock >= 2) and moved * 3 >= active


def _started(points: list[Point], span: int | None) -> list[Point]:
    """The readings of a window in use. Before its first use a window reads 0%
    with no reset time (Claude) or one that moves with the clock (ChatGPT,
    OpenCode Go). A reset time that holds still at 0% is a window just begun."""
    if not any(p.reset for p in points):
        return points if any(p.pct for p in points) else []
    held = {p.reset for a, b in zip(points, points[1:]) if a.reset and b.reset
            and abs(b.reset - a.reset) < min(5, (b.t - a.t) / 2) for p in (a, b)}
    points = [p for p in points if not p.reset or p.t < p.reset]  # a late read of the last window
    used = []
    for p in points:
        if p.pct or (p.reset and (p.reset in held or not span or p.reset - p.t < span - SAME_RESET)):
            used.append(p)
        elif used and used[-1].pct and used[-1].reset and p.t < used[-1].reset - SAME_RESET:
            # Keep the first early return to idle, not its moving deadline.
            # A later first-use time can anchor the actual new cycle.
            used.append(p._replace(reset=None))
    return used


def _granted(group: list[Point], p: Point, span: int | None) -> bool:
    """A new reset time whose window began after the old window's last
    reading but before its reset was due, with use to give back. A provider's
    slightly early natural reset (Google) is not one."""
    old, last, span = group[0].reset, group[-1], p.span or span
    if not (old and p.reset and span and last.pct):
        return False
    return last.t < p.reset - span <= p.t and p.reset - span < old - SAME_RESET


def _same_period(a: Point, b: Point, bounds: list[float]) -> bool:
    return same_plan(a.plan, b.plan) and bisect_right(bounds, a.t) == bisect_right(bounds, b.t)


def _fixed(points: list[Point], span: int | None, watched_since: float, bounds: list[float]) -> list[dict]:
    groups: list[tuple[str, list[Point], float | None]] = []
    for p in points:
        group = groups[-1][1] if groups else None
        same = group is not None and _same_period(group[-1], p, bounds)
        if not group:
            groups.append(("window", [p], None))
            continue
        last, reset = group[-1], group[0].reset
        moved = (reset is None) != (p.reset is None) or (reset and p.reset and abs(p.reset - reset) > SAME_RESET)
        fell = _fell(last.pct, p.pct)
        if not same:
            groups.append(("plan", [p], None))
        elif moved and p.reset and groups[-1][2] is not None and not any(q.pct for q in group):
            # Transfer the idle reset, not a second bonus or an idle stretch.
            opened = p.reset - (p.span or span) if p.span or span else None
            baseline = [] if opened and last.t <= opened <= p.t else [last._replace(reset=p.reset)]
            groups[-1] = ("reset", [*baseline, p], groups[-1][2])
        elif moved and _granted(group, p, span):
            groups.append(("reset", [p], last.pct))
        elif fell and reset and p.t < reset - SAME_RESET:
            groups.append(("reset", [p], round(last.pct - p.pct, 3)))
        elif moved or fell:
            groups.append(("window", [p], None))
        else:
            group.append(p)
    out = []
    for i, (start, group, gave) in enumerate(groups):
        first, reset = group[0], group[0].reset
        before = groups[i - 1][1][-1].t if i else watched_since - 1
        after = groups[i + 1][1][0].t if i + 1 < len(groups) else None
        # Later readings can supply the actual billing month where the first
        # reading only knew the approximate 30-day span.
        duration = group[-1].span or first.span or span
        # A window is at 0% where it started (reset minus span), but that start
        # counts only if Fuse was already reading the account then: before
        # that, usage elsewhere may fill the gap unseen. A start before the
        # last cycle's last reading is not one (an early reset that kept its time).
        anchored = False
        if start != "plan" and reset and duration and before < reset - duration <= first.t:
            anchor = Point(reset - duration, 0.0, reset, 0.0 if first.used is not None else None, None, 0, first.plan, duration)
            anchored = _same_period(anchor, first, bounds)
            if anchored and (first.pct > 0 or anchor.t < first.t):
                group = [anchor, *group]
        key = reset if start == "window" and reset and (not i or reset != groups[i - 1][1][0].reset) else first.t
        # A cycle cut short by an early reset or a new plan is over.
        ends = min(reset, after) if reset and after else reset or after
        # The request that opened the window can share its start second.
        out.append({"reset_at": int(key), "points": group, "rolling": 0, "ends": ends, "start": start, "span": duration,
                    "gave": gave, "include_start": anchored})
    return out


def _rolling(points: list[Point], span: int, bounds: list[float]) -> list[dict]:
    out = []
    current: list[Point] = []
    limit = 0.0
    for p in points:
        cold = p.pct <= 1.0
        gave = None
        if not current or p.t > limit:
            current = []
            if not cold:
                continue
            start = "window"
        elif not _same_period(current[-1], p, bounds):
            start = "plan"
        elif _fell(current[-1].pct, p.pct):
            start, gave = "reset", round(current[-1].pct - p.pct, 3)
        elif cold and len(current) == 1 and current[0].pct <= 1.0:
            prior = out.pop()
            start, gave = prior["start"], prior["gave"]
        else:
            current.append(p)
            continue
        if out:
            out[-1]["ends"] = min(out[-1]["ends"], p.t)
        # Only a new cold start can extend the observation span. A partial
        # reset or upgrade still has units that can expire at the old limit.
        if cold:
            limit = p.t + span
        current = [p]
        out.append({"reset_at": int(p.t + span), "points": current, "rolling": 1, "ends": int(limit), "start": start,
                    "gave": gave})
    return out


def _meter(provider: str, key: str) -> str:
    if not key.startswith("m:"):
        return split_key(key)[0]
    if provider == "claude" and key.startswith("m:seven_day_"):
        family = key.removeprefix("m:seven_day_")
        if family in ("fable", "opus", "sonnet", "haiku", "mythos"):
            return "m:" + family
    if provider == "chatgpt":
        # ChatGPT's additional limits name a model, optionally followed by
        # a display window. A base model does not include its mini variant.
        name = _slug(key[2:], 62).removesuffix("_limit")
        model = re.sub(r"_(?:5_hour|daily|weekly|monthly|usage|\d+[smhd])$", "", name).removesuffix("_limit")
        if model in ("spark", "codex_spark"):
            return "m:spark"
        if model and model not in ("model", "unknown"):
            return "m:" + model
    return "m:unknown"


def _belongs(provider: str, group: str, model: str) -> bool:
    name = model.lower().rsplit("/", 1)[-1]
    if group.startswith("m:"):
        if group == "m:unknown":
            return False
        if provider == "chatgpt" and group != "m:spark":
            return group[2:] == _slug(name, len(name))
        return group[2:] in name.replace("_", "-").split("-")
    owns = GROUP_MODELS.get((provider, group))
    return owns(name) if owns else not group


def _full(points: list[Point], until: float | None = None) -> list[tuple[float, float]]:
    """Blocked after the cap through the next reading or retirement.
    Spans have inclusive ends at second precision; a reset second belongs
    to the new window, even if the last reading before it was capped."""
    spans = []
    for i, p in enumerate(points):
        if p.pct < CAPPED:
            continue
        end = p.reset - 1 if p.reset else None
        if i + 1 < len(points):
            nxt = points[i + 1]
            end = min(end or nxt.t, nxt.t)
            if nxt.reset and nxt.span and p.t < nxt.reset - nxt.span <= end:
                end = nxt.reset - nxt.span - 1
        elif until is not None:
            end = min(end or until, until)
        if end and end > p.t:
            if spans and spans[-1][1] == p.t:
                spans[-1] = (spans[-1][0], end)
            else:
                spans.append((p.t, end))
    return spans


def _measure(cycle: dict, events: list, times: list[float], provider: str) -> dict:
    from . import metering

    return metering.measure(cycle, events, times, provider)


_FIELDS = ("provider", "plan_id", "plan", "span", "start_at", "end_at", "readings", "closed", "rolling", "clean",
           "pct_total", "pct_clean", "used_total", "used_clean", "cost_total", "cost_clean", "tok_in", "tok_cache_read",
           "tok_cache_write", "tok_out", "tok_reasoning", "events", "unmetered", "offsite_pct", "peak_share", "model_mix",
           "start_kind", "reset_pct", "cost_offer", "parts")
_COLUMNS = ("credential_id", "k", "reset_at", *_FIELDS, "computed_at")


def _save_cycles(conn, cred_id: int, since: float, values: list[dict], *, full: bool) -> int:
    # Include cycles that began before the cutoff but whose reset we may replace.
    cutoff = iso(since)
    earliest = min((v["reset_at"] for v in values), default=int(since)) - SAME_RESET
    rows = conn.execute(f"""SELECT id, k, reset_at, {', '.join(_FIELDS)} FROM quota_cycles
                            WHERE credential_id=? AND (end_at>=? OR reset_at>=?)""" + db.for_update(conn),
                        (cred_id, cutoff, earliest))
    existing = {(r["k"], r["reset_at"]): r for r in rows}
    if full:
        # Pruning lost the beginning of these cycles. Even the key of a
        # surviving tail can change when its first read or plan split is gone.
        kept = {key for key, r in existing.items() if r["start_at"] < cutoff}
        through = {}
        for key in kept:
            k = key[0]
            through[k] = max(through.get(k, ""), existing[key]["end_at"])
        values = [v for v in values if (v["k"], v["reset_at"]) not in kept and v["start_at"] > through.get(v["k"], "")]
    resets: dict[str, list[int]] = {}
    changed = []
    for v in values:
        if not full:
            resets.setdefault(v["k"], []).append(v["reset_at"])
        old = existing.pop((v["k"], v["reset_at"]), None)
        # computed_at dates the stored measurement, not every pass over it.
        if old is None or any(old[c] != v[c] for c in _FIELDS):
            changed.append(tuple(v[c] for c in _COLUMNS))

    # Apply reset tolerance only to unmatched rows: two real cycles can be close.
    for times in resets.values():
        times.sort()
    obsolete = []
    for (k, reset), r in existing.items():
        times = resets.get(k, ())
        i = bisect_left(times, reset - SAME_RESET)
        if r["start_at"] >= cutoff or (i < len(times) and times[i] <= reset + SAME_RESET):
            obsolete.append((r["id"],))
    if obsolete:
        conn.executemany("DELETE FROM quota_cycles WHERE id=?", obsolete)
    if changed:
        updates = ", ".join(f"{c}=excluded.{c}" for c in (*_FIELDS, "computed_at"))
        conn.executemany(
            f"INSERT INTO quota_cycles ({', '.join(_COLUMNS)}) VALUES ({','.join('?' * len(_COLUMNS))}) "
            f"ON CONFLICT(credential_id, k, reset_at) DO UPDATE SET {updates}", changed,
        )
    return len(values)


def _samples(cycle, events, times, provider, period_start):
    """Partition a meter into disjoint observations. Weekly limits need not
    reset several times to show a change. Never count a poll as a sample."""
    points, span = cycle["points"], cycle["span"]
    if not span or cycle["start"] != "window" or not cycle["ends"]:
        return
    first = 0
    for i, p in enumerate(points):
        if p.pct >= CAPPED or p.t > cycle["ends"] + SAME_RESET:
            break
        if (p.busy and i == first) or p.t < period_start:
            first = i + 1
            continue
        if i == first:
            continue
        if _fell(points[i - 1].pct, p.pct) or not same_plan(p.plan, points[first].plan):
            yield None
            first = i
            continue
        if p.busy or p.pct - points[first].pct < changes.MIN_MOVE:
            continue
        include_start = cycle.get("include_start") and not first
        lo = (bisect_left if include_start else bisect_right)(times, points[first].t)
        if bisect_right(times, p.t) - lo < changes.MIN_REQUESTS:
            continue
        part = _measure({**cycle, "points": points[first:i + 1], "include_start": include_start},
                        events, times, provider)
        yield changes.observation(part, int(points[first].t), int(p.t), span)
        first = i


def _plan_at(periods, when: str) -> int | None:
    for period in reversed(periods):
        if period["started_at"] <= when and (period["ended_at"] is None or when < period["ended_at"]):
            return period["plan_id"]
    return None


def build(cred_id: int, *, full: bool = False) -> int | None:
    """Recompute the account's cycles that its kept readings cover: the
    current ones (a span back plus a day), or every one when full. None
    means a pending price walk or concurrent plan edit deferred this account."""
    now = time.time()
    cutoff = now - KEEP_DAYS * 86400
    span = 7 * 86400
    if not full:
        # The latest reply alone may omit a long meter. Use saved spans as
        # a hint, then check all the runs we are about to replace.
        saved = db.fetchone("SELECT MAX(span) AS span FROM quota_cycles WHERE credential_id=? AND (closed=0 OR end_at>=?)",
                            (cred_id, iso(now - span - 86400)))
        span = max(span, int(saved["span"] or 0))
    while True:
        since = cutoff if full else max(cutoff, now - span - 86400)
        # Read a further span to include cycles straddling the rewrite range.
        load = max(cutoff, since - span)
        rows = db.fetchall(
            "SELECT taken_at, provider, plan, invokes, busy, windows FROM quota_readings WHERE credential_id=? AND taken_at>=? ORDER BY taken_at, id",
            (cred_id, iso(load)),
        )
        if not rows:
            return 0
        series = _series(rows)
        longest = max((p.span or 0 for runs in series.values() for run in runs for p in run.points), default=0)
        if full or longest <= span:
            break
        span = longest
    provider = rows[-1]["provider"]
    # Each plan period after the first starts new cycles, also where the
    # readings name no plan (a change the owner dated on /plans).
    period_sql = """SELECT cp.id, cp.plan_id, cp.started_at, cp.ended_at, p.tier
                    FROM credential_plans cp LEFT JOIN sub_plans p ON p.id=cp.plan_id
                    WHERE cp.credential_id=? ORDER BY cp.started_at, cp.id"""
    periods = db.fetchall(period_sql, (cred_id,))
    bounds = sorted({ts(p["started_at"]) for p in periods[1:]})
    current = max((p for p in periods if p["ended_at"] is None), key=lambda p: p["id"], default=None)
    measure_since = since
    period_start = None
    # Mixed sources can have unmarked paid traffic in their history.
    if current and current["plan_id"] and provider not in MIXED_BILLING:
        period_start = ts(current["started_at"])
        # Ten daily samples plus two days of freshness fit the readings
        # already loaded. Only the usual range goes back to quota_cycles.
        measure_since = min(since, max(period_start, now - 12 * changes.DAY))
    cycles = []
    full_at = {}
    for k, runs in series.items():
        for i, run in enumerate(runs):
            points, span = run.points, run.span
            full_at.setdefault(k, []).extend(_full(points, run.end))
            used = _started(points, span)
            if _drifts(used):
                found = _rolling(points, span, bounds) if span else []
            else:
                # As in current_keys, seeing a sibling earlier does not mean
                # we were watching this meter when its window began.
                found = _fixed(used, span, points[0].t, bounds)
            if i and found and (found[0]["points"][0].t == points[0].t or found[0]["reset_at"] == runs[i - 1].points[-1].reset):
                # The old and new meters can report the same deadline. Keep
                # both halves, with no reset credit or cross-gap measurement.
                found[0].update(start="plan", reset_at=int(points[0].t), include_start=False)
            for cycle in found:
                if run.end is not None:
                    cycle["ends"] = min(cycle["ends"] or run.end, run.end)
                # A confirmed grant is evidence even before the first request.
                # Its idle marker is replaced, not added to, on the next build.
                observed = cycle["points"]
                if (len(observed) >= 2 or cycle["gave"]) and observed[0].t >= load and observed[-1].t >= measure_since:
                    cycles.append({"k": k, "span": observed[0].span or span, **cycle})
    events = []
    gain_at = rules.gain(rules.offers(), provider, credential_id=cred_id)
    if cycles:
        lo = min(c["points"][0].t for c in cycles)
        hi = max(c["points"][-1].t for c in cycles)
        cost = PLAN_COST if provider == "opencode_go" else "estimated_cost_micros"
        events = db.fetchall(
            f"""SELECT created_at, model, source_type, prompt_tokens, cached_tokens, cache_write_tokens, output_tokens, reasoning_tokens,
                      total_tokens, {cost} AS estimated_cost_micros, pricing_known, count_request, usage_status, request_status
               FROM usage_events WHERE credential_id=? AND created_at>=? AND created_at<=? AND {PLAN_USAGE} ORDER BY created_at""",
            (cred_id, iso(lo), iso(hi)),
        )
        began = [p["started_at"] for p in periods]
        for i, ev in enumerate(events):
            tier = periods[max(bisect_right(began, ev["created_at"]) - 1, 0)]["tier"] if periods else None
            events[i] = {**ev, "tier": tier, "outside": rules.outside_plan(provider, tier, str(ev["model"] or ""))}
    stamp = iso(now)
    values = []
    # A reset seen again after another (a provider's early reset) keys the same cycle: the longer one stays.
    cycles.sort(key=lambda c: len(c["points"]))
    cycles = list({(c["k"], c["reset_at"]): c for c in cycles}.values())
    by_group: dict[str, tuple[list, list[float]]] = {}
    series = {}
    for cycle in sorted(cycles, key=lambda c: c["points"][0].t):
        group = _meter(provider, cycle["k"])
        if group not in by_group:
            mine = events if not group else [ev for ev in events if _belongs(provider, group, str(ev["model"] or ""))]
            by_group[group] = (mine, [ts(ev["created_at"]) for ev in mine])
        cycle["gain_at"] = gain_at
        cycle["blocked"] = []
        for k, spans in full_at.items():
            if not spans or k == cycle["k"] or _meter(provider, k) not in ("", group):
                continue
            # A sibling's cap matters only within this cycle. Intervals for
            # each meter are disjoint and ordered by both start and end.
            lo = bisect_left(spans, cycle["points"][0].t, key=lambda s: s[1])
            hi = bisect_right(spans, cycle["points"][-1].t, key=lambda s: s[0])
            cycle["blocked"].extend(spans[lo:hi])
        measured = _measure(cycle, *by_group[group], provider)
        if period_start is not None and measured["end_at"] >= current["started_at"]:
            samples = series.setdefault(cycle["k"], [])
            if (measured["offsite_pct"] or measured["unmetered"] or cycle["start"] != "window"
                    or (measured["events"] and not measured["clean"])):
                samples.append(None)
            elif measured["pct_clean"] >= changes.MIN_MOVE:
                samples.extend(_samples(cycle, *by_group[group], provider, period_start))
        if cycle["points"][-1].t < since:
            continue
        values.append({**measured, "credential_id": cred_id, "provider": provider, "k": cycle["k"][:64],
                       "reset_at": cycle["reset_at"], "span": cycle["span"], "rolling": cycle["rolling"],
                       "closed": 1 if cycle["ends"] and cycle["ends"] <= now else 0, "start_kind": cycle["start"],
                       "reset_pct": cycle["gave"],
                       "computed_at": stamp})
    with db.tx() as conn:
        # A concurrent correction can change cycle boundaries, offers and
        # exclusions. Never relabel measurements made against an older plan.
        if conn.execute(period_sql + db.for_update(conn), (cred_id,)).fetchall() != periods:
            queue_rebuild(conn, cred_id)
            return None
        # A stalled price walk must not freeze every other account.
        pending = {r["key"] for r in conn.execute("SELECT key FROM schema_meta WHERE key LIKE 'reprice_pending:%'")}
        if pending and any(db._reprice_marker(provider, model) in pending for model in {e["model"] for e in events}):
            return None
        for value in values:
            value["plan_id"] = _plan_at(periods, value["end_at"])
        if current and any(series.values()):
            changes.record(conn, cred_id, current, series, now)
        saved = _save_cycles(conn, cred_id, since, values, full=full)
    deadline = min((c["ends"] for c in cycles if c["ends"] and c["ends"] > now), default=None)
    if deadline:
        _close_at[cred_id] = deadline
    else:
        _close_at.pop(cred_id, None)
    return saved


def queue_rebuild(conn, cred_id: int) -> None:
    """Version the request so a concurrent build cannot clear a newer correction."""
    conn.execute(_UPSERT, (REBUILD_PREFIX + str(cred_id), str(time.time_ns())))


def build_due() -> int:
    """Rebuild accounts with new readings, expired windows or tier corrections
    (all accounts once prices or past events changed), and drop
    readings past KEEP_DAYS. Cycles are kept for good."""
    global _last_id
    prices = db.fetchone("SELECT value FROM schema_meta WHERE key='reprice_completed'")
    prices_at = f"v11:{prices['value'] if prices else ''}:{rules.digest(rules.offers())}"
    seen = db.fetchone("SELECT value FROM schema_meta WHERE key=?", (PRICES_KEY,))
    full = seen is None or seen["value"] != prices_at
    now = time.time()
    cutoff = iso(now - KEEP_DAYS * 86400)
    db.execute("DELETE FROM quota_readings WHERE taken_at<? LIMIT 5000", (cutoff,))
    queued = {int(r["key"][len(REBUILD_PREFIX):]): r for r in db.fetchall(
        "SELECT key, value FROM schema_meta WHERE key LIKE ?", (REBUILD_PREFIX + "%",))}
    rows = db.fetchall("SELECT credential_id, MAX(id) AS top FROM quota_readings WHERE id>? AND taken_at>=? GROUP BY credential_id",
                       (0 if full else _last_id, cutoff))
    retry = db.fetchone("SELECT value FROM schema_meta WHERE key=?", (RETRY_KEY,))
    due = {int(row["credential_id"]): full for row in rows}
    pending = {cid: False for cid, deadline in _close_at.copy().items() if deadline <= now}
    if retry and not full:
        pending.update({int(k): v for k, v in json.loads(retry["value"]).items()})
    pending.update(dict.fromkeys(queued, True))
    if pending and not full:
        # Deletion cascades to readings, but not to persisted retries.
        marks = ",".join("?" * len(pending))
        retained = db.fetchall(f"""SELECT DISTINCT credential_id FROM quota_readings
                                   WHERE credential_id IN ({marks}) AND taken_at>=?""", (*pending, cutoff))
        for row in retained:
            cid = int(row["credential_id"])
            due[cid] = pending[cid]
    for cid in pending:
        _close_at.pop(cid, None)
    failed = {}
    for cred_id, rebuild in due.items():
        try:
            if build(cred_id, full=rebuild) is None:
                failed[cred_id] = rebuild
        except Exception:
            failed[cred_id] = rebuild
            logger.warning("Plan cycles for credential %s not rebuilt", cred_id, exc_info=True)
    # Acknowledge successes without losing full-pass failures on restart.
    if full or failed or retry or queued:
        with db.tx() as conn:
            for cid, marker in queued.items():
                if cid not in failed:
                    conn.execute("DELETE FROM schema_meta WHERE key=? AND value=?", (marker["key"], marker["value"]))
            if failed:
                conn.execute(_UPSERT, (RETRY_KEY, json.dumps(failed)))
            elif retry:
                conn.execute("DELETE FROM schema_meta WHERE key=?", (RETRY_KEY,))
            if full:
                conn.execute(_UPSERT, (PRICES_KEY, prices_at))
    _last_id = max((int(row["top"]) for row in rows), default=_last_id)
    return len(due)


async def build_due_job() -> None:
    await asyncio.to_thread(build_due)
