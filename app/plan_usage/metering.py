"""Join a quota cycle to the requests behind each measured stretch.

The meter and gross cost keep moving even where the price of a percentage
point is unknown. Only retained stretches contribute to capacity or bonuses.
"""

from __future__ import annotations

import json
from bisect import bisect_left, bisect_right

from .. import db
from . import rules
from .windows import same_plan


def _charge(part, ev, micros, factor, peak):
    rate = peak / factor
    prompt, cached, written = int(ev["prompt_tokens"] or 0), int(ev["cached_tokens"] or 0), int(ev["cache_write_tokens"] or 0)
    output = int(ev["output_tokens"] or 0)
    for j, n in enumerate((max(prompt - cached - written, 0), cached, written, output)):
        part["tok"][j] += n * rate
    seen = part["mix"].setdefault(ev["model"] or "", [0.0, 0.0])
    seen[0] += micros * rate
    seen[1] += int(ev["total_tokens"]) * rate
    part["cost"] += micros * rate
    if prompt >= 272_000:
        part["long_cost"] += micros * rate
    # Price the promotion in actual API dollars, not peak-adjusted units.
    part["offer"] += micros * (1 - 1 / factor)
    if part["factor"] != factor:
        part["factor"] = 0
    part["requests"] += int(ev["count_request"])
    return int(ev["reasoning_tokens"] or 0) * rate


def _settled(points, times, blocked):
    """An idle-to-idle burst, confirmed by a further quiet poll. Logs and
    counters can lag each other during the burst, but not across its edges."""
    start, end, check = points[0], points[-2], points[-1]
    if (start.invokes is None or start.invokes < 0 or check.busy or check.invokes != end.invokes
            or check.pct != end.pct or check.used != end.used or end.pct <= start.pct
            or start.t // 86400 != check.t // 86400 or any(lo < check.t and hi > start.t for lo, hi in blocked)):
        return False
    lo = bisect_left(times, start.t)
    hi = bisect_right(times, check.t)
    if hi == lo or times[lo] <= start.t or times[hi - 1] >= end.t:
        return False
    for a, b in zip(points, points[1:]):
        if (b.invokes is None or b.invokes < a.invokes or b.t <= a.t
                or b.pct < a.pct or b.reset != a.reset or b.plan != a.plan
                or (a.used is not None and b.used is not None and b.used < a.used)
                or b.invokes - start.invokes < bisect_right(times, b.t) - lo):
            return False
    # Every row in a candidate burst is a priced, counted completion.
    return end.invokes - start.invokes == hi - lo


def measure(cycle: dict, events: list, times: list[float], provider: str) -> dict:
    from . import cycles as c

    points = cycle["points"]
    first = points[0]
    last = next((p for p in points if p.pct >= c.CAPPED), points[-1])
    account_meter = not c._meter(provider, cycle["k"]) and provider != "nanogpt"
    blocked = cycle.get("blocked", ())
    gain_at = cycle.get("gain_at")
    unknown_gain = getattr(gain_at, "uncertain", None)
    gross = retained = peak = count = unmetered = 0
    reasoning = idle = offsite = 0.0
    parts = {}
    complete = True
    anomaly = False
    skipped_days = set()
    pending = []
    pending_uncertain = False
    pending_missing = 0
    burst = None
    level = first.pct
    lo = bisect_left(times, first.t) if cycle.get("include_start") else bisect_right(times, first.t)
    a = first
    busy = first.busy
    for j, (prev, b) in enumerate(zip(points, points[1:]), 1):
        if prev is last:
            break
        # Revisit only the quota weight, never the cost stretches or the
        # stricter evidence for change detection. No pending cost may cross.
        if not prev.busy:
            boundary = account_meter and not pending and prev.pct == round(level, 3)
            if boundary and burst is not None and _settled(points[burst:j + 1], times, blocked):
                day = c.iso(prev.t)[:10]
                part = parts[day, day]
                part["uncertain_pct"] = round(part["uncertain_pct"] - (level - points[burst].pct), 3)
            burst = j - 1 if boundary and b.busy else None
        anomaly |= b.pct < prev.pct - c.NOISE_PCT
        busy |= b.busy
        hi = bisect_right(times, b.t)
        invoked = b.invokes - a.invokes if account_meter and a.invokes is not None and b.invokes is not None else 0
        # A request may move the meter before it is logged. Wait one poll
        # for missing completions, never merging into a clipped reading.
        if (account_meter and b.busy and a is prev and b is not last and points[j + 1].pct < c.CAPPED
                and (hi == lo or invoked > hi - lo)):
            continue
        # Do not count a small dip and recovery as new consumption.
        rise = max(0.0, min(last.pct, b.pct) - level)
        level += rise
        active = account_meter and (busy or invoked > 0)
        uncertain = bool(busy or invoked > hi - lo)
        busy = b.busy
        if hi == lo and not active:
            idle = round(idle + rise, 3)
            if rise:
                skipped_days.add(c.iso(b.t)[:10])
                pending.clear()
                pending_uncertain = False
                pending_missing = 0
            if rise or uncertain:
                complete = False
            a = b
            continue
        if idle >= c.OFFSITE_PCT:
            offsite += idle
        idle = 0.0
        eligible = []
        requests = missing = 0
        unpriced = False
        for i in range(lo, hi):
            ev = events[i]
            micros = int(ev["estimated_cost_micros"] or 0)
            gross += micros
            # A turn finishing past a full short window still counts if this meter moves.
            if ev.get("outside") or (not rise and any(start < times[i] <= end for start, end in blocked)):
                continue
            counted = int(ev["count_request"])
            total = int(ev["total_tokens"] or 0)
            incomplete = (not total or ev["usage_status"] == "partial" or ev["request_status"] != "success"
                          or total != int(ev["prompt_tokens"] or 0) + int(ev["output_tokens"] or 0))
            requests += counted
            if incomplete:
                missing += 1
                unmetered += counted
                pending_missing += counted
            if incomplete or not counted or not micros or not ev["model"] or ev["usage_status"] != "complete":
                uncertain = True
                burst = None
            if unknown_gain and unknown_gain(ev["model"] or "", ev.get("created_at") or c.iso(times[i]),
                                             tier=ev.get("tier"), window=cycle["k"]):
                unpriced = True
            if total:
                unpriced |= not ev["pricing_known"] or ev["estimated_cost_micros"] is None
                eligible.append(i)
        count += requests
        capped = b.pct >= c.CAPPED
        # A clipped rise has no known denominator. Keep only an isolated,
        # completely observed single request from zero, never an overflow tail.
        single_hit = not a.pct and complete and not uncertain and count == 1 and len(eligible) == 1
        uncertain |= capped or len(eligible) != hi - lo
        if requests != hi - lo:
            burst = None
        if uncertain:
            complete = False
        end = times[hi - 1] if hi > lo else b.t
        a, lo = b, hi
        if not eligible or unpriced or missing > c.MAX_UNMETERED * requests or (capped and not single_hit):
            complete = False
            skipped_days.add(c.iso(end)[:10])
            # An empty, flat return to idle hasn't lost any quota or cost.
            if rise or eligible or pending or b.busy or invoked:
                burst = None
            pending.clear()
            pending_uncertain = False
            pending_missing = 0
            continue
        # Meter rounding can hide several requests. Carry their costs only
        # forward to the next matched rise, never into an earlier day's rate.
        pending.extend(eligible)
        pending_uncertain |= uncertain
        if not rise:
            continue
        # Without a reading at midnight a stretch is indivisible. Date it
        # by its final event and keep the lower bound for range clipping.
        day = c.iso(times[pending[-1]])[:10]
        from_day = c.iso(times[pending[0]])[:10]
        part = parts.get((from_day, day))
        for i in pending:
            ev = events[i]
            micros = int(ev["estimated_cost_micros"])
            when = ev.get("created_at") or c.iso(times[i])
            factor = (gain_at(ev["model"] or "", when, tier=ev.get("tier"), window=cycle["k"])
                      if gain_at else ev.get("gain", 1))
            multiplier = 1
            if rules.is_peak(provider, times[i]):
                peak += micros
                multiplier = rules.PEAK[provider][1]
            retained += micros
            if part is None:
                part = {"day": day, "from_day": from_day, "pct": 0.0, "uncertain_pct": 0.0,
                        "cost": 0.0, "tok": [0.0] * 4, "mix": {}, "offer": 0.0,
                        "factor": factor, "long_cost": 0.0, "requests": 0, "accounted_missing": 0}
                parts[from_day, day] = part
            if provider in c.MIXED_BILLING:
                part["mixed"] = part.get("mixed", False) or ev.get("source_type") != f"{provider}:subscription"
            reasoning += _charge(part, ev, micros, factor, multiplier)
        part["pct"] += rise
        if pending_uncertain or from_day != day:
            part["uncertain_pct"] += rise
            if round(rise, 3):
                part["accounted_missing"] += pending_missing
        pending.clear()
        pending_uncertain = False
        pending_missing = 0
    if pending:
        complete = False
        skipped_days.add(c.iso(times[pending[-1]])[:10])
    if idle >= c.OFFSITE_PCT:
        offsite += idle

    pct_total = max(0.0, last.pct - first.pct)
    used_total = last.used - first.used if last.used is not None and first.used is not None else None
    names = {p.plan for p in points}
    days = list(parts.values())
    tok = [round(sum(p["tok"][j] for p in days)) for j in range(4)]
    standard = round(sum(p["cost"] for p in days))
    offered = round(sum(p["offer"] for p in days))
    moved = sum(p["pct"] for p in days)
    clean = (not anomaly and moved > 0 and any(p["requests"] for p in days) and standard > 0 and sum(tok) > 0
             and max(sum(tok), gross, standard, round(reasoning)) <= db.SQLITE_INT_MAX
             and all(same_plan(a, b) for a in names for b in names))
    pct_clean = moved if clean else 0.0
    used_clean = None
    if clean and used_total is not None:
        used_clean = used_total * pct_clean / pct_total if pct_total else used_total
    mix = {}
    for p in days:
        for model, (micros, _) in p["mix"].items():
            mix[model] = mix.get(model, 0) + micros
        p["pct"] = round(p["pct"], 3)
        for key in ("cost", "offer", "long_cost"):
            p[key] = round(p[key])
        p["tok"] = [round(n) for n in p["tok"]]
        p["mix"] = {m: [round(cost), round(t)] for m, (cost, t) in p["mix"].items() if cost}
        p["uncertain"] = bool(p["uncertain_pct"] or p["day"] in skipped_days or not p["pct"])
        p["uncertain_pct"] = round(p["uncertain_pct"], 3)
    return {
        "complete": complete and clean,
        "start_at": c.iso(first.t), "end_at": c.iso(last.t), "readings": len(points),
        "plan": last.plan, "pct_total": round(pct_total, 3), "pct_clean": round(pct_clean, 3),
        "used_total": used_total, "used_clean": used_clean,
        "cost_total": min(gross, db.SQLITE_INT_MAX), "cost_clean": standard if clean else 0,
        "cost_offer": min(offered, db.SQLITE_INT_MAX) if clean else 0,
        "tok_in": tok[0] if clean else 0, "tok_cache_read": tok[1] if clean else 0,
        "tok_cache_write": tok[2] if clean else 0, "tok_out": tok[3] if clean else 0,
        "tok_reasoning": round(reasoning) if clean else 0, "events": count, "unmetered": unmetered,
        "offsite_pct": round(offsite, 3), "clean": 1 if clean else 0,
        "peak_share": round(peak / retained, 4) if provider in rules.PEAK and retained else None,
        "model_mix": json.dumps({m: round(cost) for m, cost in mix.items() if cost} if clean else {}, separators=(",", ":")),
        "parts": json.dumps(days if clean else [], separators=(",", ":")),
    }
