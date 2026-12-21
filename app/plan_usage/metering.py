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


def measure(cycle: dict, events: list, times: list[float], provider: str) -> dict:
    from . import cycles as c

    points = cycle["points"]
    first = points[0]
    last = next((p for p in points if p.pct >= c.CAPPED), points[-1])
    account_meter = not c._meter(provider, cycle["k"]) and provider != "nanogpt"
    blocked = cycle.get("blocked", ())
    gain_at = cycle.get("gain_at")
    gross = retained = peak = count = unmetered = 0
    reasoning = idle = offsite = 0.0
    parts = {}
    complete = True
    spans_days = anomaly = False
    level = first.pct
    lo = bisect_left(times, first.t) if cycle.get("include_start") else bisect_right(times, first.t)
    a = first
    busy = first.busy
    for prev, b in zip(points, points[1:]):
        if prev is last:
            break
        anomaly |= b.pct < prev.pct - c.NOISE_PCT
        busy |= b.busy
        if busy:
            complete = False
            # An in-flight request can move the meter before it is logged.
            # Account-wide activity cannot explain a model or group meter.
            if account_meter and b.busy and b is not last:
                continue
        hi = bisect_right(times, b.t)
        # Do not count a small dip and recovery as new consumption.
        rise = max(0.0, min(last.pct, b.pct) - level)
        level += rise
        invoked = b.invokes - a.invokes if account_meter and a.invokes is not None and b.invokes is not None else 0
        active = account_meter and (busy or invoked > 0)
        busy = b.busy
        if hi == lo and not active:
            idle = round(idle + rise, 3)
            a = b
            continue
        if idle >= c.OFFSITE_PCT:
            offsite += idle
        if idle or invoked > hi - lo:
            complete = False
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
            if incomplete or not counted or not micros or not ev["model"] or ev["usage_status"] != "complete":
                complete = False
            if total:
                unpriced |= not ev["pricing_known"] or ev["estimated_cost_micros"] is None
                eligible.append(i)
        count += requests
        capped = b.pct >= c.CAPPED
        # A clipped rise has no known denominator. Keep only an isolated,
        # completely observed single request from zero, never an overflow tail.
        single_hit = not a.pct and complete and count == 1 and len(eligible) == 1
        if capped or len(eligible) != hi - lo:
            complete = False
        a, lo = b, hi
        if not eligible or unpriced or missing > c.MAX_UNMETERED * requests or (capped and not single_hit):
            complete = False
            continue
        for i in eligible:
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
            day = when[:10]
            if day not in parts:
                parts[day] = {"day": day, "pct": 0.0, "cost": 0.0, "tok": [0.0] * 4, "mix": {},
                              "offer": 0.0, "factor": factor, "long_cost": 0.0, "requests": 0}
            reasoning += _charge(parts[day], ev, micros, factor, multiplier)
        # With no reading at midnight, do not invent the percentage split.
        # Costs stay on their request dates; movement ends on the last one.
        spans_days |= times[eligible[0]] // 86400 != times[eligible[-1]] // 86400
        parts[day]["pct"] += rise
    if idle >= c.OFFSITE_PCT:
        offsite += idle
    if idle:
        complete = False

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
        p["uncertain"] = not complete or spans_days or not p["pct"]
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
