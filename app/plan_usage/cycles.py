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
readings is lost; a fall of NOISE_PCT or less is noise. A reset the provider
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
import time
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import NamedTuple

from .. import db
from . import changes, rules
from .windows import normalize, observations, same_plan, split_key

logger = logging.getLogger(__name__)

OFFSITE_PCT = 2.0
# A fall of more than this many points before the window's reset starts a new
# cycle; a smaller one is noise (Google's percent wobbles down by up to ~1.7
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
SAME_RESET = 120
# A cycle's day is measured on its own once it moved this many points: most
# providers round to whole percents, so a smaller step says little.
PART_PCT = 10.0
KEEP_DAYS = 180
PRICES_KEY = "plan_usage_prices_at"
# Legacy events have no routing lane. A positive NanoGPT bill still
# identifies paid usage, even if today's catalog includes that model.
PLAN_USAGE = ("(source_type NOT IN ('nanogpt:paid','opencode_go:paid') "
              "AND (source_type <> 'nanogpt' OR COALESCE(reported_cost_micros, 0)=0))")
# Go reports the request's list price, including off-peak discounts that a
# generic auto price misses. An explicit price still wins.
PLAN_COST = """CASE WHEN source_type IN ('opencode_go','opencode_go:subscription')
                    AND pricing_known=1 AND reported_cost_micros>0
                    AND EXISTS (SELECT 1 FROM model_prices p WHERE p.provider='opencode_go'
                                AND p.model=usage_events.model AND p.origin='auto')
               THEN reported_cost_micros ELSE estimated_cost_micros END"""
_FMT = "%Y-%m-%dT%H:%M:%SZ"
_last_id = 0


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
        elif moved and not reset and not last.pct and groups[-1][2] is not None:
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
    if provider == "chatgpt" and "spark" in key[2:].split("_"):
        return "m:spark"
    return "m:unknown"


def _belongs(provider: str, group: str, model: str) -> bool:
    name = model.lower().rsplit("/", 1)[-1]
    if group.startswith("m:"):
        return group != "m:unknown" and group[2:] in name.replace("_", "-").split("-")
    owns = GROUP_MODELS.get((provider, group))
    return owns(name) if owns else not group


def _full(points: list[Point], until: float | None = None) -> list[tuple[float, float]]:
    """Blocked after the cap through the next reading, retirement or reset.
    The last capped reading can still block a sibling meter until its reset."""
    spans = []
    for i, p in enumerate(points):
        if p.pct < CAPPED:
            continue
        end = p.reset
        if i + 1 < len(points):
            nxt = points[i + 1]
            end = min(end or nxt.t, nxt.t)
            if nxt.reset and nxt.span and p.t < nxt.reset - nxt.span < end:
                end = nxt.reset - nxt.span
        elif until is not None:
            end = min(end or until, until)
        if end and end > p.t:
            if spans and spans[-1][1] == p.t:
                spans[-1] = (spans[-1][0], end)
            else:
                spans.append((p.t, end))
    return spans


def _measure(cycle: dict, events: list, times: list[float], provider: str) -> dict:
    points = cycle["points"]
    # Invokes and in-flight work are account-wide. They cannot explain a
    # movement on a specific model/group meter or a mixed billing lane.
    account_meter = not _meter(provider, cycle["k"]) and provider != "nanogpt"
    blocked = cycle.get("blocked", ())
    cost = offered = count = unmetered = peak = 0
    reasoning = kept = 0.0
    parts: list[dict] = []
    complete = True
    offsite, anomaly, last = 0.0, False, points[0]
    lo = bisect_left(times, last.t) if cycle.get("include_start") else bisect_right(times, last.t)
    for a, b in zip(points, points[1:]):
        if a.pct >= CAPPED:
            break
        hi = bisect_right(times, b.t)
        rise = b.pct - a.pct
        unpriced = False
        spent, tok, think, mix = 0.0, [0.0] * 4, 0.0, {}
        for i in range(lo, hi):
            ev = events[i]
            micros, total = int(ev["estimated_cost_micros"] or 0), int(ev["total_tokens"] or 0)
            cost += micros
            # A turn finishing past a full five hours can still count toward the week: then the week moves.
            if ev["outside"] or (rise <= 0 and any(start < times[i] <= end for start, end in blocked)):
                continue
            prompt, cached, written = int(ev["prompt_tokens"] or 0), int(ev["cached_tokens"] or 0), int(ev["cache_write_tokens"] or 0)
            counted, output, model = int(ev["count_request"]), int(ev["output_tokens"] or 0), str(ev["model"] or "")
            count += counted
            unmetered += counted if not total or ev["usage_status"] == "partial" else 0
            unpriced = unpriced or bool(total and not ev["pricing_known"])
            if (not counted or not total or not micros or not model or ev["usage_status"] != "complete"
                    or ev["request_status"] != "success" or prompt + output != total):
                complete = False
            rate = 1 / ev["gain"]
            offered += micros * (1 - rate)
            if rules.is_peak(provider, times[i]):
                peak += micros
                rate *= rules.PEAK[provider][1]
            spent += micros * rate
            for j, n in enumerate((max(prompt - cached - written, 0), cached, written, output)):
                tok[j] += n * rate
            think += int(ev["reasoning_tokens"] or 0) * rate
            seen = mix.setdefault(model, [0.0, 0.0])
            seen[0] += micros * rate
            seen[1] += total * rate
        anomaly = anomaly or rise < -NOISE_PCT
        traffic = hi > lo or (account_meter and (a.busy or b.busy or (a.invokes is not None and b.invokes > a.invokes)))
        last, lo = b, hi
        if rise >= OFFSITE_PCT and not traffic:
            offsite += rise
        elif not unpriced and (b.pct < CAPPED or kept < 50) and (rise or spent):
            kept += rise
            reasoning += think
            day = iso(b.t)[:10]
            if not parts or (parts[-1]["day"] != day and parts[-1]["pct"] >= PART_PCT):
                parts.append({"day": day, "pct": 0.0, "cost": 0.0, "tok": [0.0] * 4, "mix": {}})
            _join(parts[-1], {"day": day, "pct": rise, "cost": spent, "tok": tok, "mix": mix})
    if len(parts) > 1 and parts[-1]["pct"] < PART_PCT:
        tail = parts.pop()
        _join(parts[-1], {**tail, "day": parts[-1]["day"]})
    pct_total = max(0.0, last.pct - points[0].pct)
    used_total = last.used - points[0].used if last.used is not None and points[0].used is not None else None
    names = {p.plan for p in points}
    tok = [round(sum(p["tok"][j] for p in parts)) for j in range(4)]
    standard = round(sum(p["cost"] for p in parts))
    clean = (not anomaly and count > 0 and max(sum(tok), cost, standard, round(reasoning)) <= db.SQLITE_INT_MAX
             and all(same_plan(a, b) for a in names for b in names)
             and unmetered <= MAX_UNMETERED * count and sum(tok) > 0)
    pct_clean = max(0.0, kept) if clean else 0.0
    used_clean = None
    if clean and used_total is not None:
        used_clean = used_total * pct_clean / pct_total if pct_total else used_total
    mix = {}
    for p in parts:
        for model, (micros, _) in p["mix"].items():
            mix[model] = mix.get(model, 0) + micros
    return {
        "complete": complete,
        "start_at": iso(points[0].t), "end_at": iso(last.t), "readings": len(points),
        "plan": last.plan, "pct_total": round(pct_total, 3), "pct_clean": round(pct_clean, 3),
        "used_total": used_total, "used_clean": used_clean,
        "cost_total": min(cost, db.SQLITE_INT_MAX), "cost_clean": standard if clean else 0,
        "cost_offer": min(round(offered), db.SQLITE_INT_MAX),
        "tok_in": tok[0] if clean else 0, "tok_cache_read": tok[1] if clean else 0,
        "tok_cache_write": tok[2] if clean else 0, "tok_out": tok[3] if clean else 0,
        "tok_reasoning": round(reasoning) if clean else 0, "events": count, "unmetered": unmetered,
        "offsite_pct": round(offsite, 3), "clean": 1 if clean else 0,
        "peak_share": round(peak / cost, 4) if provider in rules.PEAK and cost else None,
        "model_mix": json.dumps({m: round(c) for m, c in mix.items() if c} if clean else {}, separators=(",", ":")),
        "parts": json.dumps([{"day": p["day"], "pct": round(p["pct"], 3), "cost": round(p["cost"]),
                              "tok": [round(n) for n in p["tok"]],
                              "mix": {m: [round(c), round(t)] for m, (c, t) in p["mix"].items() if c}}
                             for p in parts] if clean else [], separators=(",", ":")),
    }


def _join(part: dict, more: dict) -> None:
    part["day"] = more["day"]
    part["pct"] += more["pct"]
    part["cost"] += more["cost"]
    part["tok"] = [a + b for a, b in zip(part["tok"], more["tok"])]
    for model, (micros, tokens) in more["mix"].items():
        seen = part["mix"].setdefault(model, [0.0, 0.0])
        seen[0] += micros
        seen[1] += tokens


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
        kept = [r for r in existing.values() if r["start_at"] < cutoff]
        values = [v for v in values if not any(r["k"] == v["k"] and (
            r["reset_at"] == v["reset_at"] or r["end_at"] >= v["start_at"]) for r in kept)]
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
    obsolete = [(r["id"],) for (k, reset), r in existing.items()
                if r["start_at"] >= cutoff or any(abs(t - reset) <= SAME_RESET for t in resets.get(k, ()))]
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
        if bisect_right(times, p.t) - bisect_right(times, points[first].t) < changes.MIN_REQUESTS:
            continue
        part = _measure({**cycle, "points": points[first:i + 1], "include_start": cycle.get("include_start") and not first},
                        events, times, provider)
        yield changes.observation(part, int(points[first].t), int(p.t), span)
        first = i


def _plan_at(periods, when: str) -> int | None:
    for period in reversed(periods):
        if period["started_at"] <= when and (period["ended_at"] is None or when < period["ended_at"]):
            return period["plan_id"]
    return None


def build(cred_id: int, *, full: bool = False) -> int:
    """Recompute the account's cycles that its kept readings cover: the
    current ones (a span back plus a day), or every one when full."""
    now = time.time()
    if full:
        since = load = now - KEEP_DAYS * 86400
    else:
        last = db.fetchone("SELECT windows FROM quota_readings WHERE credential_id=? ORDER BY taken_at DESC, id DESC LIMIT 1",
                           (cred_id,))
        try:
            spans = [int(w.get("span") or 0) for w in json.loads(last["windows"] if last else "[]")]
        except (ValueError, TypeError, AttributeError):
            spans = []
        span = max([7 * 86400, *spans])
        since = now - span - 86400
        # A cycle that reaches into the range is read whole: a fixed window's
        # readings go back at most one span before its reset, so a cycle split
        # by a reset or a new plan keys and measures as a full build makes it.
        # shortcut: a window with no reset time can run longer; it is cut here.
        load = since - span
    rows = db.fetchall(
        "SELECT taken_at, provider, plan, invokes, busy, windows FROM quota_readings WHERE credential_id=? AND taken_at>=? ORDER BY taken_at, id",
        (cred_id, iso(load)),
    )
    if not rows:
        return 0
    provider = rows[-1]["provider"]
    watched_since = ts(db.fetchone("SELECT MIN(taken_at) AS t FROM quota_readings WHERE credential_id=?", (cred_id,))["t"])
    # Each plan period after the first starts new cycles, also where the
    # readings name no plan (a change the owner dated on /plans).
    periods = db.fetchall("""SELECT cp.started_at, p.tier FROM credential_plans cp LEFT JOIN sub_plans p ON p.id=cp.plan_id
                             WHERE cp.credential_id=? ORDER BY cp.started_at, cp.id""", (cred_id,))
    bounds = sorted({ts(p["started_at"]) for p in periods[1:]})
    current = db.fetchone("SELECT id, plan_id, started_at FROM credential_plans WHERE credential_id=? AND ended_at IS NULL ORDER BY id DESC LIMIT 1",
                          (cred_id,))
    measure_since = since
    period_start = None
    # Mixed sources can have unmarked paid traffic in their history.
    if current and current["plan_id"] and provider not in ("nanogpt", "opencode_go", "lyber"):
        period_start = ts(current["started_at"])
        # Ten daily samples plus two days of freshness fit the readings
        # already loaded. Only the usual range goes back to quota_cycles.
        measure_since = min(since, max(period_start, now - 12 * changes.DAY))
    series = _series(rows)
    cycles = []
    full_at = {}
    for k, runs in series.items():
        for i, run in enumerate(runs):
            points, span = run.points, run.span
            if not _meter(provider, k):
                full_at.setdefault(k, []).extend(_full(points, run.end))
            used = _started(points, span)
            if _drifts(used):
                found = _rolling(points, span, bounds) if span else []
            else:
                found = _fixed(used, span, points[0].t if i else watched_since, bounds)
            if i and found and (found[0]["points"][0].t == points[0].t or found[0]["reset_at"] == runs[i - 1].points[-1].reset):
                # The old and new meters can report the same deadline. Keep
                # both halves, with no reset credit or cross-gap measurement.
                found[0].update(start="plan", reset_at=int(points[0].t), include_start=False)
            for cycle in found:
                if run.end is not None:
                    cycle["ends"] = min(cycle["ends"] or run.end, run.end)
                if len(cycle["points"]) >= 2 and cycle["points"][0].t >= load and cycle["points"][-1].t >= measure_since:
                    cycles.append({"k": k, "span": cycle["points"][0].span or span, **cycle})
    events = []
    if cycles:
        lo = min(c["points"][0].t for c in cycles)
        hi = max(c["points"][-1].t for c in cycles)
        cost = PLAN_COST if provider == "opencode_go" else "estimated_cost_micros"
        events = db.fetchall(
            f"""SELECT created_at, model, prompt_tokens, cached_tokens, cache_write_tokens, output_tokens, reasoning_tokens,
                      total_tokens, {cost} AS estimated_cost_micros, pricing_known, count_request, usage_status, request_status
               FROM usage_events WHERE credential_id=? AND created_at>=? AND created_at<=? AND {PLAN_USAGE} ORDER BY created_at""",
            (cred_id, iso(lo), iso(hi)),
        )
        gain = rules.gain(rules.offers(), provider)
        began = [p["started_at"] for p in periods]
        events = [{**ev, "gain": gain(str(ev["model"] or ""), ev["created_at"]), "outside": bool(periods) and rules.outside_plan(
            provider, periods[max(bisect_right(began, ev["created_at"]) - 1, 0)]["tier"], str(ev["model"] or ""))} for ev in events]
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
        if not group:
            cycle["blocked"] = [span for k, spans in full_at.items() if k != cycle["k"] for span in spans]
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
        # A stalled price walk must not freeze every other account. Its
        # completion invalidates any cycles deferred here.
        pending = {r["key"] for r in conn.execute("SELECT key FROM schema_meta WHERE key LIKE 'reprice_pending:%'")}
        if pending and any(db._reprice_marker(provider, model) in pending for model in {e["model"] for e in events}):
            return 0
        # An owner can correct the tier while this build measures events.
        # Resolve it under the same lock as set_account, through the cycle writes.
        periods = conn.execute("SELECT plan_id, started_at, ended_at FROM credential_plans WHERE credential_id=? ORDER BY started_at, id"
                               + db.for_update(conn), (cred_id,)).fetchall()
        for value in values:
            value["plan_id"] = _plan_at(periods, value["end_at"])
        if current and any(series.values()):
            changes.record(conn, cred_id, current, series, now)
        return _save_cycles(conn, cred_id, since, values, full=full)


def build_due() -> int:
    """Rebuild the accounts with readings new since the last pass (all of
    them, over every kept reading, once prices or past events changed), and drop
    readings past KEEP_DAYS. Cycles are kept for good."""
    global _last_id
    prices = db.fetchone("SELECT value FROM schema_meta WHERE key='reprice_completed'")
    prices_at = f"v6:{prices['value'] if prices else ''}:{rules.digest(rules.offers())}"
    seen = db.fetchone("SELECT value FROM schema_meta WHERE key=?", (PRICES_KEY,))
    full = seen is None or seen["value"] != prices_at
    db.execute("DELETE FROM quota_readings WHERE taken_at<? LIMIT 5000", (iso(time.time() - KEEP_DAYS * 86400),))
    rows = db.fetchall("SELECT credential_id, MAX(id) AS top FROM quota_readings WHERE id>? GROUP BY credential_id",
                       (0 if full else _last_id,))
    top = _last_id
    failed = False
    for row in rows:
        try:
            build(int(row["credential_id"]), full=full)
        except Exception:
            failed = True
            logger.warning("Plan cycles for credential %s not rebuilt", row["credential_id"], exc_info=True)
        top = max(top, int(row["top"]))
    if failed:
        return len(rows)
    _last_id = top
    if full:
        db.execute("INSERT INTO schema_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                   (PRICES_KEY, prices_at))
    return len(rows)


async def build_due_job() -> None:
    await asyncio.to_thread(build_due)
