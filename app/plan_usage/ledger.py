"""Account traffic credited to subscriptions, before any capacity estimates.

Keep money in integer micros until display. A retry still spends tokens and
quota even when it does not increment the logical request count.
"""

from __future__ import annotations

import json
from collections import defaultdict

from .. import db
from . import catalog, cycles, rules
from .windows import epoch, num


def usd(micros: int) -> float:
    """Round half up to four decimal places, after summing integer micros."""
    return (micros + 50) // 100 / 10_000


def _periods(ids, marks):
    rows = db.fetchall(
        f"""SELECT c.id AS cid, s.type AS provider, cp.id, cp.started_at, cp.ended_at, cp.detected, p.tier
            FROM credentials c JOIN sources s ON s.id=c.source_id
            LEFT JOIN credential_plans cp ON cp.credential_id=c.id
            LEFT JOIN sub_plans p ON p.id=cp.plan_id AND p.provider=s.type
            WHERE c.id IN ({marks}) ORDER BY c.id, cp.started_at, cp.id""", ids)
    # Old periods can predate the catalog. Respect owner choices, exact names
    # and then unambiguous aliases, in that order (as in catalog.match).
    aliases = defaultdict(set)
    exact = set()
    if any(r["detected"] and not r["tier"] for r in rows):
        for plan in catalog.plans():
            exact.add((plan["provider"], plan["tier"]))
            for name in catalog.aliases(plan):
                aliases[plan["provider"], name].add(plan["tier"])
    providers, tiers, starts = {}, {}, {}
    boundaries = defaultdict(list)
    for r in rows:
        cid, provider = r["cid"], r["provider"]
        key = provider, (r["detected"] or "").strip().lower()
        tier = r["tier"]
        if not tier:
            if key in exact or key in rules.OUTSIDE_PLAN:
                tier = key[1]
            elif len(aliases[key]) == 1:
                tier = next(iter(aliases[key]))
        tiers[cid, r["id"]] = tier
        if r["started_at"]:
            boundaries[cid].append(r["started_at"])
        if r["ended_at"] is None:
            if cid in providers:
                starts[cid] = r["started_at"]
            else:
                # A first profile read isn't an upgrade. With a known change,
                # never backdate either tier to untracked account history.
                tiers[cid, None] = tier
        providers[cid] = provider
    return providers, tiers, starts, boundaries


def _windows(raw):
    try:
        values = json.loads(raw or "[]")
    except ValueError:
        return {}
    if not isinstance(values, list):
        return {}
    return {w["k"]: w for w in values if isinstance(w, dict) and isinstance(w.get("k"), str) and num(w.get("pct")) is not None}


def _caps(ids, marks, start, end, boundaries):
    """Only read likely full snapshots and their successors. Do not treat an
    in-flight turn as overage when a continuing meter still advances."""
    rows = db.fetchall(
        f"""SELECT q.credential_id, q.provider, q.taken_at, q.windows, n.taken_at AS next_at, n.windows AS next_windows
            FROM quota_readings q LEFT JOIN quota_readings n ON n.id=(
                SELECT r.id FROM quota_readings r WHERE r.credential_id=q.credential_id AND r.taken_at>q.taken_at
                ORDER BY r.taken_at, r.id LIMIT 1)
            WHERE q.credential_id IN ({marks}) AND q.taken_at<?
              AND (REPLACE(q.windows,' ','') LIKE '%"pct":100%' OR REPLACE(q.windows,' ','') LIKE '%"pct":99.%')
              AND (q.taken_at>=? OR q.id=(SELECT r.id FROM quota_readings r
                   WHERE r.credential_id=q.credential_id AND r.taken_at<? ORDER BY r.taken_at DESC, r.id DESC LIMIT 1))
            ORDER BY q.credential_id, q.taken_at, q.id""", (*ids, end, start, start))
    caps = defaultdict(list)
    for row in rows:
        before, after = _windows(row["windows"]), _windows(row["next_windows"])
        cid, at = row["credential_id"], row["taken_at"]
        # A model or group hitting its own limit does not block the account.
        full = [w for k, w in before.items() if not cycles._meter(row["provider"], k) and float(w["pct"]) >= cycles.CAPPED]
        if not full or any(float(after[k]["pct"]) > float(before[k]["pct"]) for k in before.keys() & after.keys()):
            continue
        # Reading times are inclusive at the right; the reset itself belongs
        # to the next window. A missing follow-up is uncertainty, not a bill.
        lo = cycles.iso(cycles.ts(at) + 1)
        hi = cycles.iso(cycles.ts(row["next_at"]) + 1) if row["next_at"] else end
        until = max(cycles.iso(reset) if (reset := epoch(w.get("reset"))) else hi for w in full)
        hi = min(hi, until, end)
        if hi <= max(start, lo):
            continue
        flat = any(w["k"] in after and float(after[w["k"]]["pct"]) >= cycles.CAPPED for w in full)
        spans = caps[cid]
        # A new plan needs its own full reading even if both meters look flat.
        if (spans and spans[-1][2] == lo and spans[-1][3] == flat
                and not any(spans[-1][1] <= t < lo for t in boundaries[cid])):
            spans[-1][2] = hi
        else:
            spans.append([cid, lo, hi, flat])
    return caps


_DETAIL = """SUM(count_request) AS requests,
             SUM(CASE WHEN request_status='success' THEN count_request ELSE 0 END) AS ok,
             SUM(prompt_tokens) AS prompt, SUM(cached_tokens) AS cached, SUM(cache_write_tokens) AS written,
             SUM(output_tokens) AS output, SUM(reasoning_tokens) AS reasoning,"""
_VALUE = f"""SUM(total_tokens) AS total, SUM({cycles.PLAN_COST}) AS cost,
             SUM(CASE WHEN pricing_known=0 AND total_tokens>0 AND NOT {cycles.PASS_VALUE} THEN 1 ELSE 0 END) AS unpriced"""


_BATCH = 128


def _batches(ids, start, end, caps):
    """Pack whole accounts together. Split a long history only at the start
    of the next cap, so the uncapped gaps are counted exactly once."""
    group, spans = [], []
    for cid in ids:
        own = caps[cid]
        if len(own) > _BATCH:
            lo = start
            for i in range(0, len(own), _BATCH):
                stop = i + _BATCH
                hi = own[stop][1] if stop < len(own) else end
                yield (cid,), lo, hi, own[i:stop]
                lo = hi
            continue
        if len(spans) + len(own) > _BATCH:
            yield group, start, end, spans
            group, spans = [], []
        group.append(cid)
        spans.extend(own)
    if group:
        yield group, start, end, spans


def _aggregate(ids, start, end, spans, bucket, detail):
    marks = ",".join("?" * len(ids))
    cases, args = [], []
    for cid, lo, hi, flat in spans:
        # A cap on a previous plan says nothing about the new period.
        cases.append("WHEN usage_events.credential_id=? AND created_at>=? AND created_at<? "
                     "AND (cp.started_at IS NULL OR cp.started_at<?) THEN ?")
        args.extend((cid, lo, hi, lo, 2 if flat else 1))
    cap = "CASE " + " ".join(cases) + " ELSE 0 END" if cases else "0"
    return db.fetchall(
        f"""SELECT usage_events.credential_id AS cid, cp.id AS period_id, model, source_type, {cap} AS capped,
                   SUBSTR(created_at, 1, ?) AS bucket, MIN(created_at) AS first, {_DETAIL if detail else ''} {_VALUE}
            FROM usage_events LEFT JOIN credential_plans cp ON cp.credential_id=usage_events.credential_id
                AND cp.started_at<=created_at AND (cp.ended_at IS NULL OR created_at<cp.ended_at)
            WHERE usage_events.credential_id IN ({marks}) AND created_at>=? AND created_at<? AND {cycles.PLAN_USAGE}
            GROUP BY cid, period_id, model, source_type, capped, bucket""", (*args, bucket, *ids, start, end))


def _groups(ids, start, end, *, bucket=0, detail=False):
    """Aggregate in SQL, splitting only on boundaries that affect inclusion."""
    marks = ",".join("?" * len(ids))
    providers, tiers, starts, boundaries = _periods(ids, marks)
    caps = _caps(ids, marks, start, end, boundaries)
    included, uncertain = [], set()
    for batch in _batches(ids, start, end, caps):
        for row in _aggregate(*batch, bucket, detail):
            cid, model = row["cid"], row["model"] or ""
            provider, tier = providers.get(cid), tiers.get((cid, row["period_id"]))
            if provider == "routerplus":
                from ..sources.routerplus import PASS_MODEL

                # Require the recorded Pass lane and the full covered model ID, never today's tier.
                if row["source_type"] == "routerplus:subscription" and model == PASS_MODEL:
                    included.append(row)
                continue
            if rules.outside_plan(provider, tier, model):
                continue
            # Claude's cache TTL tags are pricing metadata, not billing evidence.
            tagged = provider in cycles.MIXED_BILLING and row["source_type"] == f"{provider}:subscription"
            if provider in cycles.MIXED_BILLING and not tagged:
                uncertain.add(cid)
            if row["capped"] and not tagged:
                uncertain.add(cid)
                if row["capped"] == 2:
                    continue
            if (not row["period_id"] and cid in starts) or (not tier and any(
                    rules.outside_plan(provider, t, model) for p, t in rules.OUTSIDE_PLAN if p == provider)):
                uncertain.add(cid)
            included.append(row)
    return included, starts, uncertain


def summarize(ids, since: str, end: str) -> dict[int, dict]:
    """Included usage in [since,end), and the portion on the current plan."""
    ids = tuple(dict.fromkeys(ids))
    result = {}
    for i in range(0, len(ids), _BATCH):
        result.update(_summarize(ids[i:i + _BATCH], since, end))
    return result


def _summarize(ids, since, end):
    rows, starts, uncertain = _groups(ids, since, end)
    result = {cid: {"cost": 0, "first": None, "unpriced": 0, "current_cost": 0, "current_first": None,
                    "current_start": starts.get(cid), "uncertain": cid in uncertain} for cid in ids}
    for row in rows:
        item = result[row["cid"]]
        first = row["first"]
        item["cost"] += int(row["cost"])
        item["first"] = min(item["first"] or first, first)
        item["unpriced"] += int(row["unpriced"])
        if not item["current_start"] or first >= item["current_start"]:
            item["current_cost"] += int(row["cost"])
            item["current_first"] = min(item["current_first"] or first, first)
    return result


def daily(cred_id: int, start: str, end: str, *, plan_only: bool) -> list:
    """Per UTC date and model. Reconciliation includes paid traffic too."""
    if plan_only:
        return _groups((cred_id,), start, end, bucket=10, detail=True)[0]
    return db.fetchall(
        f"""SELECT SUBSTR(created_at, 1, 10) AS bucket, model, {_DETAIL} {_VALUE}
            FROM usage_events WHERE credential_id=? AND created_at>=? AND created_at<?
            GROUP BY bucket, model""", (cred_id, start, end))


def hourly(cred_id: int, start: str, end: str) -> list:
    rows, _, _ = _groups((cred_id,), start, end, bucket=13)
    hours = defaultdict(lambda: [0, 0])
    for r in rows:
        hours[r["bucket"]][0] += int(r["cost"])
        hours[r["bucket"]][1] += int(r["total"])
    return [[int(cycles.ts(hour + ":00:00Z")), usd(cost), tokens] for hour, (cost, tokens) in sorted(hours.items())]
