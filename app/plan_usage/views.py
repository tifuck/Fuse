"""What the Plans page reads (/plans.json, /plans/account/<id>.json).

Tier estimates describe the plan. Account usage, model-specific data and
prices paid are only for their owner and admins. Temporary quota boosts
change utilization, not the standard capacity buyers compare.
"""

from __future__ import annotations

import json
import time
from bisect import bisect_right
from datetime import date, timedelta
from functools import lru_cache
from itertools import groupby

from .. import accounts, db
from . import catalog, changes, fetch, ledger, reports, rules
from .capture import HEARTBEAT
from .cycles import KEEP_DAYS, iso, ts
from .estimates import (
    MIN_CLEAN_PCT, MONTH, _ALONE, _CONFIDENCE, _TRACE, _by_model, _confidence,
    _parts, _per_window, _possible, _solve, _spans, _untrusted, by_window, capacity, model_values, project,
)
from .windows import num, observations, same_plan, split_key

_BASE_LABELS = {"5h": "5-hour", "7d": "Weekly", "1d": "Daily", "30d": "Monthly", "plan": "Plan"}
_PUBLIC_CAP = ("usd", "tokens", "min_tokens", "units", "confidence", "rolling", "long_share", "limited")
_DISPLAY_PCT = 10.0


def window_label(k: str) -> str:
    if k.startswith("m:seven_day_"):
        return k.removeprefix("m:seven_day_").replace("_", " ").capitalize() + " weekly"
    if k.startswith("m:"):
        return k[2:].replace("_", " ").capitalize()
    head, _, tail = k.rpartition(":")
    if head:
        return f"{head.replace('_', ' ').title()} {_BASE_LABELS.get(tail, tail).lower()}"
    return _BASE_LABELS.get(k, k.replace("_", " ").capitalize())


def _usd(micros) -> float | None:
    return None if micros is None else round(micros / 1e6, 4)


def _ratio(a, b) -> float | None:
    return round(a / b, 3) if a is not None and b else None


def _range(days: int, now: float) -> tuple[str, str]:
    """Whole UTC dates, including today; end is exclusive."""
    end = ts(iso(now)[:10] + "T00:00:00Z") + 86400
    return iso(end - days * 86400) if days else "", iso(end)


def _mixed_credit(c) -> bool:
    # Older Lyber balances used an ordinary monthly key, before the
    # provider adapter distinguished banked and prepaid credit.
    group, base = split_key(c["k"])
    return c["provider"] == "lyber" and (group == "mixed_credits" or base in ("30d", "plan", "monthly")
                                         or (c["span"] or 0) >= 28 * 86400)


def _measured(c) -> bool:
    return bool(c["clean"] and c["pct_clean"] >= MIN_CLEAN_PCT and c["cost_clean"] > 0 and not _mixed_credit(c))


def _evidence(c) -> bool:
    # Small clean cycles support trends, not rates or coverage penalties.
    if not c["clean"]:
        return bool(c["events"]) and not _mixed_credit(c)
    return _measured(c)


def _anchor(c) -> bool:
    return (_measured(c) and not c["rolling"] and not c["k"].startswith("m:") and (c["span"] or 0) >= 7 * 86400)


def _clip(c, since: str, end: str):
    """Restrict a straddling cycle's clean observations, not just its end date.
    Older summaries without dated evidence cannot be apportioned."""
    contained = since <= c["start_at"] and c["end_at"] < end
    if contained and since[:10] < c["start_at"][:10]:
        return c
    original = json.loads(c["parts"] or "[]")
    # Use precise cycle bounds on partial days. Otherwise accept only whole
    # days; a pending charge can predate the first reading.
    lower = since[:10] if since <= c["start_at"] else since
    parts = [p for p in original if lower <= p.get("from_day", p["day"]) + "T00:00:00Z"
             and (c["end_at"] < end or p["day"] < end[:10])]
    if contained and len(parts) == len(original):
        return c
    if not parts:
        return None
    mix = {}
    for p in parts:
        for model, (cost, _) in p["mix"].items():
            mix[model] = mix.get(model, 0) + cost
    tokens = {key: sum(p["tok"][i] for p in parts)
              for i, key in enumerate(("tok_in", "tok_cache_read", "tok_cache_write", "tok_out"))}
    pct = round(sum(p["pct"] for p in parts), 3)
    total = c["pct_total"] * pct / c["pct_clean"] if c["pct_clean"] else 0
    # Reconcile whole-cycle counters before clipping away their matching requests.
    return {**c, **tokens, "untrusted": _untrusted(c), "parts": json.dumps(parts), "model_mix": json.dumps(mix),
            "clean": bool(c["clean"] and c["pct_clean"] > 0 and c["cost_clean"] > 0),
            "pct_total": total, "pct_clean": pct, "cost_clean": sum(p["cost"] for p in parts),
            "cost_offer": sum(p.get("offer", 0) for p in parts), "used_clean": None,
            "events": sum(p.get("requests", 0) for p in parts)}


def _caps(cycles: list) -> dict:
    caps = {}
    for k in dict.fromkeys(c["k"] for c in cycles):
        mine = [c for c in cycles if c["k"] == k]
        cap = capacity(mine)
        if cap is not None:
            caps[k] = {**cap, "rolling": any(c["rolling"] and _measured(c) for c in mine)}
    return caps


def _projection(measured, caps, spans, provider, tier, expected):
    if provider == "routerplus":
        return None, None, {"confidence": None, "limited": False, "reasons": []}
    # Compare includes private meters. Only generic reasons can leave this scope.
    reasons = set()
    possible, tokens, confidence = project(measured, caps, spans, provider, tier, reasons=reasons)
    if possible is None or any(k not in caps for k in expected):
        reasons.add("missing")
    limited = bool(reasons & {"missing", "mixed", "coverage"})
    return possible, tokens, {"confidence": confidence, "limited": limited, "reasons": sorted(reasons)}


def _offered(cycles: list) -> int:
    """Actual covered use survives a clip below the projection threshold.
    Overlapping windows can describe the same requests; count one per group."""
    covered: dict[str, int] = {}
    for c in cycles:
        k = c["k"]
        if c["clean"] and not _mixed_credit(c) and not k.startswith("m:"):
            covered[k] = covered.get(k, 0) + int(c["cost_offer"] or 0)
    groups: dict[str, int] = {}
    for k, amount in covered.items():
        group = split_key(k)[0]
        groups[group] = max(groups.get(group, 0), amount)
    return sum(groups.values())


def _bonus(cycles: list, caps: dict[str, dict], spans: dict[str, float], since: str) -> tuple[int, int]:
    """Early resets since `since` and the quota they gave back (USD micros at
    measured capacity), on the long fixed windows the monthly value uses. One
    reset clears a group's windows together: count its largest."""
    groups: dict[str, tuple[int, int]] = {}
    for k, cap in caps.items():
        if k.startswith("m:") or cap.get("rolling") or (spans.get(k) or 0) < 7 * 86400:
            continue
        given = [c["reset_pct"] for c in cycles if c["k"] == k and c["start_kind"] == "reset" and c["reset_pct"]
                 and c["start_at"] >= since and (c["clean"] or not (c["events"] or c["cost_total"] or c["pct_total"]))]
        value = round(sum(given) * cap["usd"] * 1e4)
        group = split_key(k)[0]
        if given and value > groups.get(group, (0, 0))[1]:
            groups[group] = (len(given), value)
    return sum(n for n, _ in groups.values()), sum(v for _, v in groups.values())


def _account_name(row, extra: dict) -> str:
    email = str(extra.get("email") or (extra.get("billing") or {}).get("email") or "").strip()
    return (email or str(row["label"] or "") or f"Account {row['id']}")[:120]


_CYCLE_COLUMNS = ("credential_id, provider, plan_id, plan, start_kind, k, reset_at, span, start_at, end_at, closed, rolling, clean, "
                  "pct_total, pct_clean, used_clean, cost_total, cost_clean, tok_in, tok_cache_read, tok_cache_write, "
                  "tok_out, events, unmetered, offsite_pct, peak_share, model_mix, reset_pct, cost_offer, parts")


def _trend(daily: dict[str, list]) -> dict:
    """Compare two calendar halves using measured quota, never interpolated days."""
    days = sorted(d for d, group in daily.items() if any(p["pct"] > 0 for p in group))
    if len(days) < 4:
        return {}
    first, last = date.fromisoformat(days[0]), date.fromisoformat(days[-1])
    split = (first + timedelta(days=((last - first).days + 1) // 2)).isoformat()
    earlier, recent = [d for d in days if d < split], [d for d in days if d >= split]
    if min(len(earlier), len(recent)) < 2:
        return {}

    before, after = ({p["regime"] for day in half for p in daily[day]} for half in (earlier, recent))
    # Deleted accounts have no stable identity to match across halves.
    common = {r for r in before & after if r[0][0] is not None}
    cautions = []
    if before != after:
        cautions.append("Coverage changed")
    if len({r[0] for r in before | after}) < len(before | after):
        cautions.append("Meter lifecycle changed")
    if not common:
        cautions.append("No shared plan period")
        if any(p["open"] for d in days for p in daily[d]):
            cautions.append("Provisional")
        return {"trend": {k: {"from": days[0], "through": days[-1], "split": split,
                              "before": None, "after": None, "percent": None, "caution": "; ".join(cautions)}
                          for k in ("usd", "tokens")}}

    def sample(half):
        group = []
        dates = []
        small = []
        for day in half:
            parts = [p for p in daily[day] if p["regime"] in common]
            moved = sum(p["pct"] for p in parts)
            if moved > 0:
                group.extend(parts)
                dates.append(day)
                if moved < MIN_CLEAN_PCT:
                    small.append(moved)
        # Several small days can support a comparison together. A single
        # tiny tail beside one substantial day isn't a second measurement.
        if sum(small) < MIN_CLEAN_PCT and len(dates) - len(small) < 2:
            return None
        pct = sum(p["pct"] for p in group)
        cost = sum(p["cost"] for p in group)
        if len(dates) < 2 or not cost:
            return None
        tokens = sum(sum(p["tok"]) for p in group)
        mix, weights = {}, {}
        for p in group:
            cid = p["regime"][0][0]
            weights[cid] = weights.get(cid, 0) + p["pct"] / pct
            for model, (micros, _) in p["mix"].items():
                mix[model] = mix.get(model, 0) + micros / cost
        uncertain = sum(p.get("uncertain_pct", p["pct"] if p.get("uncertain") else 0) for p in group)
        observed = pct + sum(p.get("excluded_pct", 0) for p in group)
        long = None if any(p.get("long_cost") is None for p in group) else sum(p["long_cost"] for p in group) / cost
        return {"usd": cost / 1e4 / pct, "tokens": tokens * 100 / pct, "mix": mix, "long": long, "dates": dates,
                "weights": weights, "trend_only": any(p["trend_only"] for p in group),
                "cache": sum(p["tok"][1] for p in group) / tokens if tokens else 0,
                "sparse": len(dates) < 3 or pct < 20 or sum(p.get("requests", 0) for p in group) < changes.MIN_REQUESTS,
                "open": any(p["open"] for p in group), "visible": all(p["visible"] for p in group),
                "uncertain": not tokens or long is None or uncertain > pct * 0.2 or pct < 0.8 * observed
                or any(p["untrusted"] or p.get("mixed") for p in group)}

    a, b = sample(earlier), sample(recent)
    if not a or not b:
        return {}
    if a["open"] or b["open"]:
        cautions.append("Provisional")
    if a["trend_only"] or b["trend_only"]:
        cautions.append("Includes small samples not plotted")
    if a["uncertain"] or b["uncertain"] or not a["mix"] or not b["mix"]:
        cautions.append("Limited evidence")
    workload = []
    # Same accounts, but at least a fifth of the measured quota shifted between them.
    if sum(abs(weight - b["weights"][cid]) for cid, weight in a["weights"].items()) >= 0.4 - 1e-9:
        workload.append("Account weights changed")
    if a["mix"] and b["mix"]:
        # A fifth of normalized spend moved between models.
        change = sum(abs(a["mix"].get(k, 0) - b["mix"].get(k, 0)) for k in a["mix"].keys() | b["mix"].keys())
        if change >= 0.4:
            workload.append("Model mix changed")
    if abs(a["cache"] - b["cache"]) >= 0.15:
        workload.append("Cache use changed")
    if a["long"] is not None and b["long"] is not None and abs(a["long"] - b["long"]) >= 0.15:
        workload.append("Long prompt share changed")
    if workload:
        cautions.extend(workload if a["visible"] and b["visible"] else ["Workload changed"])
    if a["tokens"] and b["tokens"]:
        usd, tokens = (b[k] / a[k] - 1 for k in ("usd", "tokens"))
        if usd * tokens < 0 or abs(usd - tokens) >= changes.MIN_CHANGE - 1e-9:
            cautions.append("API value and tokens diverge")
    if a["sparse"] or b["sparse"]:
        cautions.append("Sparse data")
    return {"trend": {k: {"from": a["dates"][0], "through": b["dates"][-1], "split": split,
                         "before": round(a[k], digits), "after": round(b[k], digits),
                         "percent": round(100 * (b[k] / a[k] - 1), 1) if a[k] else None,
                         "caution": "; ".join(cautions) or None}
                      for k, digits in (("usd", 4), ("tokens", 0))}}


def _series(parts: list[dict], private: bool) -> dict:
    """Roll small movements forward for display only. Never backdate a tail."""
    def estimate(group):
        result = _per_window(group)
        values = {"usd": result["usd"], "tokens": sum(result["tokens"].values())}
        if private:
            values["measured_pct"] = round(sum(p["pct"] for p in group), 2)
            values["cache_share"] = _ratio(result["tokens"]["cache_read"], values["tokens"])
        return values

    # A rounded meter or a read crossing midnight can put cost on a day
    # with no rise. Pair it within its own cycle, never another account's.
    daily: dict[str, list] = {}
    for _, cycle in groupby(parts, key=lambda p: p["cycle"]):
        pending, buckets = [], []
        for p in cycle:
            pending.append(p)
            if p["pct"] > 0:
                buckets.append(pending)
                pending = []
        if not buckets:
            continue
        buckets[-1].extend(pending)
        for bucket in buckets:
            daily.setdefault(bucket[-1]["day"], []).extend(bucket)
    groups, pending = [], []
    for _, group in sorted(daily.items()):
        pending.extend(p for p in group if not p["trend_only"])
        if sum(p["pct"] for p in pending) >= _DISPLAY_PCT:
            groups.append(pending)
            pending = []
    if pending:
        if sum(p["pct"] for p in pending) >= MIN_CLEAN_PCT:
            groups.append(pending)
        elif groups:
            groups[-1].extend(pending)
    points = []
    for group in groups:
        point = {"day": group[-1]["day"], **estimate(group), "open": any(p["open"] for p in group)}
        factors = {p.get("factor", 1) for p in group}
        if factors != {1} and all(p["visible"] for p in group):
            point["factor"] = factors.pop() if len(factors) == 1 else 0
        points.append(point)
    measured = [p for group in groups for p in group]
    return {**(estimate(measured) if measured else {}), **_trend(daily), "points": points}


def _history_series(rows: list, *, private: bool = False) -> list[dict]:
    # Match Compare's eligible cycles for rates, points and confidence. Small
    # cycles can support a trend together, but never across periods or meters.
    measured = [c for c in rows if _measured(c)]
    small = {}
    parts = []
    for i, c in enumerate(rows):
        regime = ((c["credential_id"], c["period_id"]), c["epoch"], c["rolling"])
        if c["pct_clean"] < MIN_CLEAN_PCT:
            small[regime] = small.get(regime, 0) + c["pct_clean"]
        mine = _parts(c)
        untrusted = not c["credential_id"] or _untrusted(c)
        for p in mine:
            if p["pct"] <= 0 and p["cost"] <= 0:
                continue
            try:
                date.fromisoformat(p["day"])
            except (TypeError, ValueError):
                continue
            limited = untrusted or not p["cost"] or not p["mix"] or "" in p["mix"]
            parts.append({**p, "cycle": i, "open": not c["closed"] and p is mine[-1], "visible": c["visible"],
                          "untrusted": limited, "uncertain": limited or p.get("uncertain"),
                          "regime": regime, "trend_only": bool(measured) and c["pct_clean"] < MIN_CLEAN_PCT})
    if small:
        parts = [p for p in parts if rows[p["cycle"]]["pct_clean"] >= MIN_CLEAN_PCT or small[p["regime"]] >= MIN_CLEAN_PCT]
    if not parts:
        return []
    rows = measured or rows
    if not measured or any(_untrusted(c) for c in rows):
        confidence = "low"
    elif all(not c["events"] and not json.loads(c["parts"] or "[]") for c in rows):
        # Original summaries had no request counts or dated evidence.
        grade = _confidence(sum(c["pct_clean"] for c in rows), [c["cost_clean"] / c["pct_clean"] for c in rows])
        confidence = min(grade, "medium", key=_CONFIDENCE.index)
    else:
        confidence = capacity(rows)["confidence"]
    out = [{"model": None, **_series(parts, private), "confidence": confidence}]
    visible = [p for p in parts if p["visible"]]
    rates = [p for p in visible if not p["trend_only"]]
    spans = {c["span"] for c in rows if c["visible"] and c["span"]}
    values = model_values(rates)
    for model, value in sorted(values.items(), key=lambda v: -v[1]["pct"]):
        # A mixed day shows no one model's rate: only days on this one are points.
        alone = [p for p in visible if p["cost"] and p["mix"].get(model, (0, 0))[0] >= _ALONE * p["cost"]]
        share = rules.model_share(rows[0]["provider"], rows[0]["tier"], model)
        capped = share < 1 and not rows[0]["k"].startswith("m:") and spans == {7 * 86400}
        out.append({"model": model, **_series(alone, private), "usd": value["usd"], "tokens": value["tokens"],
                    "confidence": value["confidence"], **({"share": share} if capped else {}),
                    "cycles": len({p["cycle"] for p in rates if p["mix"].get(model, (0, 0))[0] >= _TRACE * p["cost"]})})
    return out


def _account_history(rows: list) -> list[dict]:
    # The list price says nothing about who received a promotion. Keep
    # different billing periods apart even when the tier did not change.
    periods: dict[tuple[int, int | None], list] = {}
    for c in rows:
        if c["account_id"] is not None:
            periods.setdefault((c["account_id"], c["period_id"]), []).append(c)
    out = []
    for (account_id, period_id), group in periods.items():
        period = group[0]
        out.append({
            "account_id": account_id, "period_id": period_id,
            "start": period["started_at"], "end": period["ended_at"],
            "price_usd": _usd(period["price_micros"]), "period_months": period["period_months"] or 1,
            "monthly_usd": _usd(catalog.monthly_cost(period, None)),
            "cycles": len(group), "series": _history_series(group, private=True),
        })
    return [p for p in out if p["series"]]


def history(user_id: int, is_admin: bool, days: int = 0) -> dict:
    """Tier capacity by the day it was measured on, never carried into missing
    days. A weekly window has a point for every day that moved it enough
    (_DISPLAY_PCT), like a five-hour one, not one per week.

    Independent meters may finish on different days. Keep them separate so
    an absent group cannot look like a quota cut.
    """
    now = time.time()
    today = iso(now)[:10]
    since, end = _range(days, now)
    rows = db.fetchall(
        """SELECT c.provider, p.tier, c.credential_id, c.span, c.start_at, c.clean,
                  c.plan_id, c.k, c.end_at, c.closed, c.pct_total, c.pct_clean, c.cost_clean, c.used_clean,
                  c.events, c.rolling, c.offsite_pct, c.unmetered,
                  c.tok_in, c.tok_cache_read, c.tok_cache_write, c.tok_out, c.model_mix, c.parts,
                  CASE WHEN ? OR a.id IS NOT NULL THEN 1 ELSE 0 END AS visible,
                  a.id AS account_id, cp.id AS period_id, cp.started_at, cp.ended_at, cp.price_micros, cp.period_months
           FROM quota_cycles c JOIN sub_plans p ON p.id=c.plan_id AND p.provider=c.provider
           LEFT JOIN credentials a ON a.id=c.credential_id AND (? OR a.donated_by=?)
           LEFT JOIN credential_plans cp ON cp.id=(
               SELECT h.id FROM credential_plans h WHERE h.credential_id=c.credential_id AND h.plan_id=c.plan_id
               AND h.started_at<=c.end_at AND (h.ended_at IS NULL OR c.end_at<h.ended_at)
               ORDER BY h.started_at DESC, h.id DESC LIMIT 1)
           WHERE c.clean=1 AND c.pct_clean>0 AND (c.pct_clean>=? OR c.parts<>'[]') AND c.end_at>=? AND c.end_at<?
           ORDER BY c.end_at, c.id""",
        (int(is_admin), int(is_admin), user_id, MIN_CLEAN_PCT, since, end))
    _, _, boundaries = _readings(now)
    meters: dict[tuple[int, str], list] = {}
    for row in rows:
        if row["k"].startswith("m:") and not row["visible"]:
            continue
        c = _clip(row, since, end)
        # Only dated observations can combine sub-threshold movements.
        # A legacy summary has no evidence of which days moved its meter.
        if c and c["pct_clean"] > 0 and c["cost_clean"] > 0 and not _mixed_credit(c):
            breaks = boundaries.get(c["credential_id"], {}).get(c["k"], ())
            meters.setdefault((c["plan_id"], c["k"]), []).append({**c, "epoch": bisect_right(breaks, c["end_at"])})
    tiers: dict[int, list] = {}
    for (plan_id, k), group in meters.items():
        series = _history_series(group)
        if series and series[0]["points"]:
            tiers.setdefault(plan_id, []).append({
                "k": k, "label": window_label(k), "series": series, "accounts": _account_history(group),
            })
    return {"tiers": tiers, "today": today, "threshold": changes.MIN_CHANGE}


@lru_cache(maxsize=256)
def _meter_cache(pool_id, cid, first_id, first):
    # Pruning the first reading invalidates the entire lifecycle.
    return {}


def _meter_epochs(pool_id, cid, first_id, last_id, first, last, count):
    """Replay only the last complete reading and new rows on ordinary appends.
    A partial reading cannot reconstruct pending omissions or previous caps."""
    cache = _meter_cache(pool_id, cid, first_id, first)
    snapshot = cache.get("snapshot")
    stamp = last_id, last, count
    if snapshot and snapshot[0] == stamp:
        return snapshot[1]

    def read_from(low):
        return db.fetchall("""SELECT taken_at, windows FROM quota_readings WHERE credential_id=?
                              AND taken_at>=? AND taken_at<=? AND id>=? AND id<=? ORDER BY taken_at, id""",
                           (cid, first, last, low, last_id))

    rows = None
    starts, boundaries = {}, {}
    if snapshot and snapshot[2]:
        (old_id, old_last, old_count), (tail, active, breaks), _ = snapshot
        if last_id > old_id and count > old_count:
            added = read_from(old_id + 1)
            if len(added) == count - old_count and added[0]["taken_at"] >= old_last:
                rows = [tail, *added]
                starts = active.copy()
                boundaries = {k: dates.copy() for k, dates in breaks.items()}
    if rows is None:
        rows = read_from(first_id)
    previous = first
    capped = set()
    resumable = False
    for row, seen, ended in observations(rows):
        for k in ended:
            starts.pop(k, None)
            capped.discard(k)
            # Like cycles._series, date a confirmed omission to the first miss.
            boundaries.setdefault(k, []).append(row["taken_at"] if k in seen else previous)
        for k in seen:
            # The first retained sighting need not be the start of a meter.
            starts.setdefault(k, row["taken_at"] if row["taken_at"] > first else "")
        explicit = {k for k, w in seen.items() if (num(w.get("cap")) or 0) > 0}
        capped.update(explicit)
        resumable = row is rows[-1] and seen.keys() == starts.keys() and explicit == capped
        previous = row["taken_at"]
    result = (rows[-1] if rows else None), starts, boundaries
    # Publish one snapshot; concurrent readers never share mutable work in progress.
    cache["snapshot"] = stamp, result, resumable
    return result


def _readings(now: float):
    rows = db.fetchall("""SELECT credential_id, MIN(id) AS first_id, MAX(id) AS last_id, COUNT(*) AS n,
                                 MIN(taken_at) AS first_at, MAX(taken_at) AS last_at
                          FROM quota_readings WHERE taken_at>=? AND taken_at<=? GROUP BY credential_id""",
                       (iso(now - KEEP_DAYS * 86400), iso(now)))
    latest, epochs, boundaries = {}, {}, {}
    pool_id = id(db.connect())
    for r in rows:
        cid = r["credential_id"]
        latest[cid], epochs[cid], boundaries[cid] = _meter_epochs(
            pool_id, cid, r["first_id"], r["last_id"], r["first_at"], r["last_at"], r["n"])
    return latest, epochs, boundaries


def _active(c, epochs) -> bool:
    keys = epochs.get(c["credential_id"])
    return keys is None or (c["k"] in keys and c["start_at"] >= keys[c["k"]])


def _gauges(latest, keys, caps, spans, now, period_start):
    current = {}
    if latest and (not period_start or latest["taken_at"] >= period_start):
        try:
            current = {w["k"]: w for w in json.loads(latest["windows"] or "[]") if isinstance(w, dict) and w.get("k")}
        except (ValueError, TypeError):
            pass
    windows = []
    for k in keys:
        w = current.get(k, {})
        cap = caps.get(k)
        stale = (w.get("pct") is None or ts(latest["taken_at"]) < now - 2 * HEARTBEAT
                 or (w.get("reset") is not None and w["reset"] <= now))
        windows.append({"k": k, "label": window_label(k), "span": w.get("span") or spans.get(k),
                        "pct": None if stale else w["pct"], "reset_at": None if stale else w.get("reset"),
                        "rolling": bool(cap and cap["rolling"]), "capacity": cap, "stale": stale})
    return windows


def page(user_id: int, is_admin: bool, days: int = 30, *, compare_only: bool = False) -> dict:
    from ..sources import PROVIDER_LABELS

    now = time.time()
    since, end = _range(days, now)
    cycles = db.fetchall(f"SELECT {_CYCLE_COLUMNS} FROM quota_cycles WHERE end_at>=? AND end_at<?", (since, end))
    latest_by_id, epochs, _ = _readings(now)
    plans = {int(p["id"]): p for p in catalog.plans()}
    allowances = {pid: catalog.published(p).get("30d") for pid, p in plans.items() if p["provider"] == "routerplus"}
    extra_column = "" if compare_only else "c.extra,"
    rows = db.fetchall(
        f"""SELECT c.id, c.label, c.disabled, c.donated_by, {extra_column} c.created_at, s.type FROM credentials c JOIN sources s ON s.id=c.source_id
           WHERE (? OR c.donated_by=?) AND (s.type='routerplus' OR c.id IN (SELECT credential_id FROM credential_plans)
              OR c.id IN (SELECT DISTINCT credential_id FROM quota_readings)
              OR c.id IN (SELECT credential_id FROM quota_cycles WHERE credential_id IS NOT NULL))
           ORDER BY s.type, c.id""", (int(is_admin), user_id)
    )
    ids = {int(r["id"]) for r in rows}
    account_plans = {int(r["credential_id"]): r for r in db.fetchall(
        "SELECT * FROM credential_plans WHERE ended_at IS NULL ORDER BY id")}
    change_log = changes.histories(ids)
    realized = {} if compare_only else ledger.summarize(list(ids), since, end)
    owners = {}
    if is_admin and not compare_only:
        donors = sorted({int(r["donated_by"]) for r in rows if r["donated_by"]})
        if donors:
            owners = {int(u["id"]): u["email"] for u in db.fetchall(
                f"SELECT id, email FROM users WHERE id IN ({','.join('?' * len(donors))})", tuple(donors))}

    by_account: dict[int, list] = {}
    by_tier: dict[int, list] = {}

    def tier_match(c):
        plan = plans.get(c["plan_id"])
        if not plan or plan["provider"] != c["provider"]:
            return False
        # An upgrade retires the old tier, not its historical measurements.
        current = account_plans.get(c["credential_id"])
        return (current and current["plan_id"] != c["plan_id"]) or _active(c, epochs)

    for raw in cycles:
        c = _clip(raw, since, end)
        if not c:
            continue
        cid = c["credential_id"]
        if not compare_only and cid in ids and _active(c, epochs):
            by_account.setdefault(cid, []).append(c)
        if tier_match(c):
            by_tier.setdefault(c["plan_id"], []).append(c)

    out_accounts = []
    for row in rows:
        cid = int(row["id"])
        account_plan = account_plans.get(cid)
        plan = plans.get(account_plan["plan_id"]) if account_plan else None
        summary = {
            "id": cid,
            "own": int(row["donated_by"] or 0) == int(user_id),
            "provider": row["type"],
            "provider_label": PROVIDER_LABELS.get(row["type"], row["type"]),
            "changes": [{**e, "label": window_label(e["k"])} for e in change_log[cid]],
        }
        identity = {
            "plan_id": int(plan["id"]) if plan else None,
            "label": plan["label"] if plan else None,
            "detected": account_plan["detected"] if account_plan is not None else "",
        }
        if row["type"] == "routerplus":
            identity["published_monthly_usd"] = allowances.get(identity["plan_id"])
        if compare_only:
            out_accounts.append({**summary, "name": _account_name(row, {}), "plan": identity})
            continue
        try:
            extra = accounts.cred_extra(row)
        except Exception:
            extra = {}
        latest = latest_by_id.get(cid)
        use = realized[cid]
        period_start = use["current_start"]
        # A catalog id survives aliases. Only use the text when no tier was resolved.
        own_cycles = [c for c in by_account.get(cid, []) if c["provider"] == row["type"]
                      and (not period_start or c["start_at"] >= period_start)
                      and (not account_plan or (c["plan_id"] == account_plan["plan_id"]
                           and (plan is not None or same_plan(c["plan"], account_plan["detected"]))))]
        evidence = [c for c in own_cycles if _evidence(c)]
        spans = _spans(evidence)
        keys = epochs.get(cid, dict.fromkeys(c["k"] for c in own_cycles))
        caps = _caps(evidence)
        windows = _gauges(latest, keys, caps, spans, now, period_start)
        cost = catalog.monthly_cost(account_plan, plan)
        possible, _, quality = _projection(evidence, caps, spans, row["type"], plan["tier"] if plan else None, keys)
        if use.get("uncertain") or use["unpriced"]:
            quality["limited"] = True
            quality["reasons"].append("ledger")
        # Lyber uses one key for both credit types. Keep the request ledger
        # in account detail without implying those dollars were included.
        used = None if row["type"] == "lyber" else int(use["cost"] or 0)
        current = None if used is None else int(use["current_cost"] or 0)
        # The full-range total can include another tier. Only the current
        # period's rate can be compared with today's price and allowance.
        first = ts(use["current_first"]) if use["current_first"] else now
        start = ts(period_start) if period_start else min(ts(row["created_at"]), first)
        # Budget whole UTC days for the range, but don't charge an upgrade
        # for time before its price period began, even on its first day.
        elapsed = max(86400, min(days * 86400, now - start))
        if period_start and period_start > since:
            elapsed = max(1, now - start)
        scale = MONTH / elapsed
        # RouterPlus reports no billing window. Show the observed Pass debit, not a monthly pace.
        used_month = round(current * scale) if current is not None and row["type"] != "routerplus" else None
        resets, bonus = _bonus(own_cycles, caps, spans, since)
        offered = _offered(own_cycles)
        # Bonus quota could be used on top of the plan's own.
        available = possible + round((bonus + offered) * scale) if possible is not None else None
        # Rises outside Fuse are gross; small falls between them net out of pct_total.
        # Offsite and unmetered counts are not available per day.
        whole = [c for c in own_cycles if c["start_at"] >= since]
        moved = sum(max(c["pct_total"], c["offsite_pct"]) for c in whole)
        out_accounts.append({
            **summary,
            "name": _account_name(row, extra),
            "owner": owners.get(int(row["donated_by"] or 0)) if is_admin else None,
            "disabled": bool(row["disabled"]),
            "read_at": latest["taken_at"] if latest else None,
            "plan": {
                **identity,
                "confirmed": bool(account_plan["confirmed"]) if account_plan is not None else False,
                "price_source": "own" if account_plan is not None and account_plan["price_micros"] is not None
                else ("list" if cost is not None else None),
                "list_confirmed": bool(plan["confirmed"]) if plan else False,
                "price_usd": _usd(account_plan["price_micros"]) if account_plan is not None else None,
                "period_months": int(account_plan["period_months"] or 1) if account_plan is not None else 1,
                "monthly_usd": _usd(cost),
            },
            "fuse_only": bool(account_plan["fuse_only"]) if account_plan is not None else False,
            "windows": windows,
            "month": {
                **quality, "unpriced": int(use["unpriced"] or 0),
                "current_usd": ledger.usd(current) if current is not None else None,
                "realized_usd": ledger.usd(used) if used is not None else None,
                "cost_usd": _usd(cost), "possible_usd": _usd(possible),
                "value_per_dollar": _ratio(possible, cost), "realized_month_usd": _usd(used_month),
                "realized_per_dollar": _ratio(used_month, cost), "utilization": _ratio(used_month, available),
                "available_usd": _usd(available), "bonus_resets": resets, "bonus_usd": _usd(bonus), "offer_usd": _usd(offered),
            },
            "offsite_share": _ratio(sum(c["offsite_pct"] for c in whole), moved),
            "unmetered_share": _ratio(sum(c["unmetered"] for c in whole), sum(c["events"] for c in whole)),
        })

    # A retired plan keeps its last measured stretch of the selected length.
    # Never present that evidence as current, or revive a removed limit.
    samples = [(pid, rows, None) for pid, rows in by_tier.items()]
    missing = [pid for pid in plans if not any(_anchor(c) for c in by_tier.get(pid, []))]
    if missing:
        older: dict[int, list] = {}
        for c in db.fetchall(
                f"""SELECT {_CYCLE_COLUMNS} FROM quota_cycles WHERE end_at<? AND clean=1 AND pct_clean>=? AND cost_clean>0
                    AND plan_id IN ({','.join('?' * len(missing))}) ORDER BY end_at DESC""",
                (since, MIN_CLEAN_PCT, *missing)):
            if tier_match(c) and _measured(c):
                older.setdefault(c["plan_id"], []).append(c)
        for plan_id, old in older.items():
            anchor = next((c for c in old if _anchor(c)), None)
            if not anchor and any(_measured(c) for c in by_tier.get(plan_id, [])):
                continue
            through = (anchor or old[0])["end_at"]
            start, stop = _range(days, ts(through))
            prior = [c for raw in old if start <= raw["end_at"] <= through and (c := _clip(raw, start, stop))]
            samples.append((plan_id, prior, through))

    tiers = {}
    for plan_id, observations, through in samples:
        plan = plans[plan_id]
        # Discarded stretches still count toward coverage, never the rate.
        evidence = [c for c in observations if _evidence(c)]
        visible = [c for c in evidence if is_admin or c["credential_id"] in ids]
        caps = _caps(evidence)
        cost = catalog.monthly_cost(None, plan)
        spans = _spans(evidence)
        historical = through is not None
        expected = set() if historical else {k for cid, current in account_plans.items()
                                             if current["plan_id"] == plan_id for k in epochs.get(cid, {})}
        possible, possible_tokens, quality = _projection(evidence, caps, spans, plan["provider"], plan["tier"], expected)
        if historical:
            quality["limited"] = True
        visible_spans = _spans(visible)
        if not is_admin:
            # Model keys themselves can name another donor's workload.
            caps = {k: w for k, w in caps.items() if not k.startswith("m:")}
            caps.update(_caps([c for c in visible if c["k"].startswith("m:")]))
            caps = {k: {f: w[f] for f in _PUBLIC_CAP if f in w} for k, w in caps.items()}
            spans.update({k: s for k, s in visible_spans.items() if k.startswith("m:")})
        if not caps:
            continue
        tier = {
            **quality, "historical": historical,
            "plan_id": plan_id, "provider": plan["provider"], "provider_label": PROVIDER_LABELS.get(plan["provider"], plan["provider"]),
            "tier": plan["tier"], "label": plan["label"],
            "monthly_usd": _usd(cost), "confirmed": bool(plan["confirmed"]),
            "accounts": len({c["credential_id"] for c in evidence if c["credential_id"] is not None and _measured(c)}),
            "windows": {k: {**cap, "label": window_label(k), "span": spans.get(k)} for k, cap in caps.items()},
            "by_window": by_window(caps),
            "models": _by_model(visible, visible_spans, plan["provider"], plan["tier"]),
            "peak_factor": rules.PEAK[plan["provider"]][1] if plan["provider"] in rules.PEAK else None,
            "possible_usd": _usd(possible), "possible_tokens": possible_tokens, "value_per_dollar": _ratio(possible, cost),
            "published": catalog.published(plan), "measured_through": through,
        }
        # Keep today's short limits intact. The dated comparison has its own
        # workload, constraints and projections, never used in account totals.
        if plan_id in tiers:
            tiers[plan_id]["fallback"] = tier
        else:
            tiers[plan_id] = tier

    result = {
        "days": days,
        "admin": is_admin,
        "accounts": out_accounts,
        "tiers": sorted(tiers.values(), key=lambda t: (t["provider"], t["monthly_usd"] or 0)),
        "catalog": [{"id": int(p["id"]), "provider": p["provider"], "tier": p["tier"], "label": p["label"],
                     "monthly_usd": _usd(catalog.monthly_cost(None, p)), "confirmed": bool(p["confirmed"]),
                     "published_monthly_usd": allowances.get(p["id"])}
                    for p in plans.values()],
    }
    if compare_only:
        return result

    # A disabled account is not part of what the subscriptions cost or could deliver now.
    active = [a for a in out_accounts if not a["disabled"]]
    priced = [a for a in active if a["month"]["cost_usd"]]
    both = [a for a in priced if a["month"]["possible_usd"] is not None]
    measured = [a for a in active if a["month"]["possible_usd"] is not None]
    tracked = [a for a in priced if a["month"]["realized_month_usd"] is not None]
    utilized = [a for a in measured if a["month"]["realized_month_usd"] is not None]
    cost_all = sum(a["month"]["cost_usd"] for a in priced)
    included = sum(realized[a["id"]]["cost"] for a in out_accounts if a["month"]["realized_usd"] is not None)
    result["totals"] = {
        "cost_usd": round(cost_all, 2),
        "realized_usd": ledger.usd(included),
        "published_monthly_usd": sum(a["plan"].get("published_monthly_usd") or 0 for a in active) or None,
        "possible_usd": round(sum(a["month"]["possible_usd"] for a in measured), 2) if measured else None,
        "value_per_dollar": _ratio(sum(a["month"]["possible_usd"] for a in both),
                                   sum(a["month"]["cost_usd"] for a in both)),
        "realized_per_dollar": _ratio(sum(a["month"]["realized_month_usd"] for a in tracked),
                                      sum(a["month"]["cost_usd"] for a in tracked)),
        "utilization": _ratio(sum(a["month"]["realized_month_usd"] for a in utilized),
                              sum(a["month"]["available_usd"] for a in utilized)),
    }
    return result


def account(user_id: int, is_admin: bool, cred_id: int, start: str, end: str) -> dict | None:
    """One account over [start, end): readings per window, Fuse cost per
    hour, cycles, Fuse's usage breakdown and the provider reports beside it."""
    row = db.fetchone("SELECT c.id, c.donated_by, s.type FROM credentials c JOIN sources s ON s.id=c.source_id WHERE c.id=?",
                      (cred_id,))
    if row is None or not (is_admin or int(row["donated_by"] or 0) == int(user_id)):
        return None
    series: dict[str, list] = {}
    for reading in db.fetchall(
            "SELECT taken_at, windows FROM quota_readings WHERE credential_id=? AND taken_at>=? AND taken_at<? ORDER BY taken_at, id",
            (cred_id, start, end)):
        t = int(ts(reading["taken_at"]))
        for win in json.loads(reading["windows"] or "[]"):
            series.setdefault(win["k"], []).append([t, win["pct"], win.get("reset")])
    hourly = ledger.hourly(cred_id, start, end)
    cycles = db.fetchall(
        f"SELECT {_CYCLE_COLUMNS} FROM quota_cycles WHERE credential_id=? AND end_at>=? AND start_at<? ORDER BY end_at DESC",
        (cred_id, start, end))

    # Keep the provider cycle's actual dates and counters intact for audit.
    # The valuation and offer chips use only the selected dates.
    def valuation(c):
        measured = _clip(c, start, end)
        if not measured or not measured["clean"] or _mixed_credit(measured):
            return {"capacity_usd": None, "offer_usd": None}
        value = round(measured["cost_clean"] * 100 / measured["pct_clean"]) if _measured(measured) else None
        return {"capacity_usd": _usd(value), "offer_usd": _usd(measured["cost_offer"])}

    return {
        "id": cred_id,
        "provider": row["type"],
        "fetchable": row["type"] in fetch.ADAPTERS,
        "start": start,
        "end": end,
        "windows": [{"k": k, "label": window_label(k), "points": pts} for k, pts in series.items()],
        "hourly": hourly,
        "cycles": [{
            "k": c["k"], "label": window_label(c["k"]), "start": c["start_at"], "end": c["end_at"],
            "closed": bool(c["closed"]), "rolling": bool(c["rolling"]), "clean": bool(c["clean"]),
            "pct": c["pct_total"], "cost_usd": _usd(c["cost_total"]),
            **valuation(c),
            "events": c["events"], "unmetered": c["unmetered"], "offsite_pct": c["offsite_pct"],
            "peak_share": c["peak_share"], "plan": c["plan"], "start_kind": c["start_kind"], "reset_pct": c["reset_pct"],
        } for c in cycles if c["pct_total"] or c["events"]],
        "periods": [{"detected": p["detected"], "plan_id": p["plan_id"], "started_at": p["started_at"], "ended_at": p["ended_at"]}
                    for p in db.fetchall("SELECT * FROM credential_plans WHERE credential_id=? ORDER BY started_at, id", (cred_id,))],
        "usage": reports.breakdown(cred_id, start, end, plan_only=True),
        "reports": [reports.compare(r, reports.breakdown(cred_id, r["period_start"], r["period_end"]))
                    for r in reports.reports(cred_id)],
    }
