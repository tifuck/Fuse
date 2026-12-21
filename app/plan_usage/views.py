"""What the Plans page reads (/plans.json, /plans/account/<id>.json).

Capacity is what 100% of a window is worth at the measured rate: the clean
cycles' API-equivalent cost (and tokens) over the percent they moved, summed
before dividing so small cycles weigh little. A plan's monthly value is its
long windows' capacity times how often they reset in a month (the tightest
one, summed over separately metered groups). Quota a provider gives back
early (a reset card, ChatGPT's reset) or stretches for a while (rules.OFFERS)
is a bonus: valued apart, it widens what an account could have used, never
the plan's value. The same quota buys different amounts of different models,
so a plan's figure follows what was used; model_values tells them apart. Everyone sees tier figures, a
property of the plan; accounts, what they used and what they cost, only
their owner and admins.
"""

from __future__ import annotations

import json
import math
import time

from .. import accounts, db
from . import catalog, changes, fetch, reports, rules
from .cycles import PLAN_COST, PLAN_USAGE, iso, ts
from .windows import same_plan, split_key

MIN_CLEAN_PCT = 5.0
MONTH = 30.44 * 86400
_BASE_LABELS = {"5h": "5-hour", "7d": "Weekly", "1d": "Daily", "30d": "Monthly", "plan": "Plan"}
_CONFIDENCE = ("low", "medium", "high")
# A model under this share of the cost is a trace: its own rate would be noise.
_TRACE = 0.02
# A day is on one model when at least this much of its cost is.
_ALONE = 0.95
# How far off a model's rate may be (one standard error) and still be shown.
_MAX_ERROR = 0.2
# Tier capacity fields that sum the donors' own cycles: admins only.
_DONOR_FIELDS = ("mix", "spread", "pct_measured", "cycles")


def window_label(k: str) -> str:
    if k.startswith("m:seven_day_"):
        return k.removeprefix("m:seven_day_").replace("_", " ").capitalize() + " weekly"
    if k.startswith("m:"):
        return k[2:].replace("_", " ").capitalize()
    head, _, tail = k.rpartition(":")
    if head:
        return f"{head.replace('_', ' ').title()} · {_BASE_LABELS.get(tail, tail)}"
    return _BASE_LABELS.get(k, k.replace("_", " ").capitalize())


def _usd(micros) -> float | None:
    return None if micros is None else round(micros / 1e6, 4)


def _ratio(a, b) -> float | None:
    return round(a / b, 3) if a is not None and b else None


def _parts(c) -> list[dict]:
    """A cycle's measured days (cycles.PART_PCT points or more each). A cycle
    from before they were kept is one, dated by its last reading."""
    parts = json.loads(c["parts"] or "[]")
    if parts:
        return parts
    tok = [int(c[f] or 0) for f in ("tok_in", "tok_cache_read", "tok_cache_write", "tok_out")]
    cost = int(c["cost_clean"] or 0)
    return [{"day": c["end_at"][:10], "pct": c["pct_clean"], "cost": cost, "tok": tok,
             "mix": {m: [v, round(sum(tok) * v / cost)] for m, v in json.loads(c["model_mix"] or "{}").items()} if cost else {}}]


def _per_window(parts: list[dict]) -> dict:
    pct = sum(p["pct"] for p in parts)
    return {
        "usd": _usd(round(sum(p["cost"] for p in parts) * 100 / pct)),
        "tokens": {name: round(sum(p["tok"][i] for p in parts) * 100 / pct)
                   for i, name in enumerate(("input", "cache_read", "cache_write", "output"))},
    }


def _solve(a: list[list[float]]) -> list[list[float]] | None:
    """The inverse of a small symmetric matrix, or None when it has none."""
    n = len(a)
    m = [[*row, *(1.0 if i == j else 0.0 for j in range(n))] for i, row in enumerate(a)]
    for i in range(n):
        top = max(range(i, n), key=lambda r: abs(m[r][i]))
        if abs(m[top][i]) <= 1e-9 * abs(a[i][i] or 1):
            return None
        m[i], m[top] = m[top], m[i]
        m[i] = [v / m[i][i] for v in m[i]]
        for r in range(n):
            if r != i and m[r][i]:
                m[r] = [v - m[r][i] * w for v, w in zip(m[r], m[i])]
    return [row[n:] for row in m]


def model_values(parts: list[dict]) -> dict[str, dict]:
    """What 100% of a window is worth on each model: {model: {usd, tokens,
    pct, confidence}}. Days on one model say it directly. Mixed days are
    split by least squares, percent = sum(cost of a model x its rate), each
    day weighted by its size; on one model that is the plain ratio. A model
    whose rate the days cannot pin down is left out."""
    cost, tokens = {}, {}
    for p in parts:
        for model, (micros, n) in p["mix"].items():
            cost[model] = cost.get(model, 0) + micros
            tokens[model] = tokens.get(model, 0) + n
    total = sum(cost.values())
    names = [m for m in cost if m and cost[m] >= _TRACE * total]
    rows = []
    for p in parts:
        seen = [p["mix"].get(m, (0, 0))[0] for m in names]
        if sum(seen) > 0 and p["pct"] > 0:
            # A trace's cost goes with the models it ran beside.
            rows.append(([v * p["cost"] / sum(seen) for v in seen], p["pct"], p["cost"]))
    found: dict[str, tuple[float, float]] = {}
    keep = list(range(len(names)))
    while len(keep) > 1 and len(rows) > len(keep):
        inverse = _solve([[sum(x[i] * x[j] / size for x, _, size in rows) for j in keep] for i in keep])
        if inverse is None:
            break
        b = [sum(x[i] * pct / size for x, pct, size in rows) for i in keep]
        rates = [sum(v * w for v, w in zip(line, b)) for line in inverse]
        worst = min(range(len(keep)), key=rates.__getitem__)
        if rates[worst] <= 0:
            keep.pop(worst)
            continue
        left = sum((pct - sum(x[i] * r for i, r in zip(keep, rates))) ** 2 / size for x, pct, size in rows) / (len(rows) - len(keep))
        found = {names[i]: (r, math.sqrt(max(0.0, left * inverse[j][j])) / r) for j, (i, r) in enumerate(zip(keep, rates))}
        break
    out = {}
    for i, model in enumerate(names):
        alone = [(x[i], pct) for x, pct, size in rows if x[i] >= _ALONE * size]
        if model in found and found[model][1] <= _MAX_ERROR:
            rate, error = found[model]
            pct = rate * sum(x[i] for x, _, _ in rows)
            confidence = "high" if pct >= 150 and error <= 0.1 else "medium" if pct >= 20 else "low"
        elif alone:
            pct = sum(p for _, p in alone)
            rate = pct / sum(c for c, _ in alone)
            confidence = _confidence(pct, [c / p for c, p in alone])
        else:
            continue
        if pct >= MIN_CLEAN_PCT:
            out[model] = {"usd": round(1e-4 / rate, 4), "tokens": round(100 / rate * tokens[model] / cost[model]),
                          "pct": pct, "confidence": confidence}
    return out


def _confidence(pct: float, each: list) -> str:
    if pct >= 150 and max(each) <= 1.5 * min(each):
        return "high"
    return "medium" if pct >= 20 else "low"


def capacity(cycles: list) -> dict | None:
    """100% of a window, from clean cycles that moved it at least MIN_CLEAN_PCT."""
    good = [c for c in cycles if c["pct_clean"] >= MIN_CLEAN_PCT]
    pct = sum(c["pct_clean"] for c in good)
    if pct <= 0:
        return None

    lows = [round(sum(c[k] for k in ("tok_in", "tok_cache_read", "tok_cache_write", "tok_out")) * 100 / c["pct_clean"])
            for c in good if c["pct_clean"] >= 20 and not c["unmetered"] and not c["offsite_pct"]]
    each = sorted(c["cost_clean"] * 100 / c["pct_clean"] for c in good)
    metered = [c for c in good if c["used_clean"] is not None]
    metered_pct = sum(c["pct_clean"] for c in metered)
    mix: dict[str, int] = {}
    for c in good:
        for model, micros in json.loads(c["model_mix"] or "{}").items():
            mix[model] = mix.get(model, 0) + int(micros)
    return {
        **_per_window([p for c in good for p in _parts(c)]),
        "min_tokens": min(lows) if len(lows) >= 2 else None,
        "units": round(sum(c["used_clean"] for c in metered) * 100 / metered_pct, 1) if metered_pct else None,
        "pct_measured": round(pct, 1),
        "cycles": len(good),
        "confidence": _confidence(pct, each),
        "spread": [_usd(each[len(each) // 4]), _usd(each[(3 * len(each)) // 4])] if len(each) >= 4 else None,
        "mix": mix,
    }


def by_window(caps: dict[str, dict]) -> dict[str, dict]:
    """100% of each window length, summed over separately metered groups
    (Antigravity's Gemini and Claude/GPT weeks): what plans compare on."""
    tightest: dict[tuple[str, str], dict] = {}
    for k, cap in caps.items():
        slot = split_key(k)
        # Two limits of one length on the same meter: the tighter one binds.
        if not k.startswith("m:") and (slot not in tightest or cap["usd"] < tightest[slot]["usd"]):
            tightest[slot] = cap
    out: dict[str, dict] = {}
    for (_, base), cap in tightest.items():
        w = out.setdefault(base, {"label": window_label(base), "usd": 0.0, "tokens": dict.fromkeys(cap["tokens"], 0),
                                  "confidence": cap["confidence"], "rolling": False})
        w["usd"] = round(w["usd"] + cap["usd"], 4)
        for name, n in cap["tokens"].items():
            w["tokens"][name] += n
        w["confidence"] = min(w["confidence"], cap["confidence"], key=_CONFIDENCE.index)
        w["rolling"] = w["rolling"] or bool(cap.get("rolling"))
    return out


def _spans(cycles: list) -> dict[str, float]:
    """Normalize by the quota fraction observed in each cycle. Calendar
    months differ in length, even on a single plan."""
    seconds, moved = {}, {}
    for c in cycles:
        if not c["span"] or c["pct_clean"] < MIN_CLEAN_PCT:
            continue
        k = c["k"]
        seconds[k] = seconds.get(k, 0) + c["span"] * c["pct_clean"]
        moved[k] = moved.get(k, 0) + c["pct_clean"]
    return {k: round(s / moved[k], 3) for k, s in seconds.items()}


def _possible(windows: dict[str, dict], spans: dict[str, float]) -> tuple[int | None, dict | None]:
    """Monthly API-equivalent value (USD micros) and tokens at full use: per
    metered group with a weekly or longer limit, take the tightest
    measured fixed window. Sum only independent groups."""
    groups: dict[str, tuple[int, dict]] = {}
    anchored = set()
    for k, cap in windows.items():
        span = spans.get(k) or 0
        if cap is None or k.startswith("m:") or not span or cap.get("rolling"):
            continue
        group = split_key(k)[0]
        if span >= 7 * 86400:
            anchored.add(group)
        resets = MONTH / span
        value = round(cap["usd"] * 1e6 * resets)
        if group not in groups or value < groups[group][0]:
            groups[group] = (value, {name: round(n * resets) for name, n in cap["tokens"].items()})
    # A short window alone cannot establish a monthly allowance, but it can
    # put a lower ceiling on a measured long window in the same group.
    groups = {k: v for k, v in groups.items() if k in anchored}
    if not groups:
        return None, None
    tokens: dict[str, int] = {}
    for _, counts in groups.values():
        for name, n in counts.items():
            tokens[name] = tokens.get(name, 0) + n
    return sum(value for value, _ in groups.values()), tokens


def _by_model(cycles: list, spans: dict[str, float], provider: str, tier: str) -> list[dict]:
    """What the plan is worth spent on one model: per window, and a month at
    full use. A model held to a share of the weekly limit gets that share."""
    found: dict[str, dict] = {}
    for k in dict.fromkeys(c["k"] for c in cycles if not c["k"].startswith("m:")):
        mine = [c for c in cycles if c["k"] == k and c["pct_clean"] >= MIN_CLEAN_PCT]
        for model, value in model_values([p for c in mine for p in _parts(c)]).items():
            found.setdefault(model, {})[k] = {**value, "label": window_label(k), "rolling": any(c["rolling"] for c in mine)}
    out = []
    for model, windows in found.items():
        share = rules.model_share(provider, tier, model)
        usd, tokens = _possible({k: {"usd": w["usd"] * (share if (spans.get(k) or 0) >= 7 * 86400 else 1),
                                     "tokens": {"all": w["tokens"] * share}, "rolling": w["rolling"]}
                                 for k, w in windows.items()}, spans)
        long = [w["confidence"] for k, w in windows.items() if (spans.get(k) or 0) >= 7 * 86400]
        out.append({"model": model, "share": share, "possible_usd": _usd(usd), "possible_tokens": tokens["all"] if tokens else None,
                    "confidence": min(long, key=_CONFIDENCE.index) if long else "low",
                    "windows": {k: {f: w[f] for f in ("label", "usd", "tokens", "confidence")} for k, w in windows.items()}})
    return sorted(out, key=lambda m: -(m["possible_usd"] or 0))


def _offered(cycles: list, spans: dict[str, float], since: str) -> int:
    """Use that offers covered since `since` (USD micros), per group on its
    long window with the most of it."""
    groups: dict[str, int] = {}
    for k, span in spans.items():
        if span >= 7 * 86400 and not k.startswith("m:"):
            group = split_key(k)[0]
            groups[group] = max(groups.get(group, 0), sum(int(c["cost_offer"] or 0) for c in cycles if c["k"] == k and c["end_at"] >= since))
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
                 and c["start_at"] >= since]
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


def _series(parts: list[dict], private: bool, minimum: float = 0) -> dict:
    """An estimate over all the parts, and one per day they end on."""
    def estimate(group):
        result = _per_window(group)
        values = {"usd": result["usd"], "tokens": sum(result["tokens"].values())}
        if private:
            values["measured_pct"] = round(sum(p["pct"] for p in group), 2)
            values["cache_share"] = _ratio(result["tokens"]["cache_read"], values["tokens"])
        return values

    daily: dict[str, list] = {}
    for p in parts:
        daily.setdefault(p["day"], []).append(p)
    return {**(estimate(parts) if parts else {}),
            "points": [{"day": day, **estimate(group), "open": any(p["open"] for p in group)}
                       for day, group in sorted(daily.items()) if sum(p["pct"] for p in group) >= minimum]}


def _history_series(rows: list, since: str, *, private: bool = False) -> list[dict]:
    parts = []
    for i, c in enumerate(rows):
        mine = _parts(c)
        # Only a cycle's last day still moves.
        parts += [{**p, "cycle": i, "open": not c["closed"] and p is mine[-1], "mix": p["mix"] if c["visible"] else {}}
                  for p in mine if p["day"] >= since[:10] and p["pct"] > 0]
    if not parts:
        return []
    out = [{"model": None, **_series(parts, private, MIN_CLEAN_PCT),
            "confidence": _confidence(sum(p["pct"] for p in parts), [c["cost_clean"] * 100 / c["pct_clean"] for c in rows])}]
    values = model_values(parts)
    for model, value in sorted(values.items(), key=lambda v: -v[1]["pct"]):
        # A mixed day shows no one model's rate: only days on this one are points.
        alone = [p for p in parts if p["cost"] and p["mix"].get(model, (0, 0))[0] >= _ALONE * p["cost"]]
        out.append({"model": model, **_series(alone, private, MIN_CLEAN_PCT), "usd": value["usd"], "tokens": value["tokens"],
                    "confidence": value["confidence"],
                    "cycles": len({p["cycle"] for p in parts if p["mix"].get(model, (0, 0))[0] >= _TRACE * p["cost"] > 0})})
    return out


def _account_history(rows: list, since: str) -> list[dict]:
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
            "cycles": len(group), "series": _history_series(group, since, private=True),
        })
    return [p for p in out if p["series"]]


def history(user_id: int, is_admin: bool, days: int = 0) -> dict:
    """Tier capacity by the day it was measured on, never carried into missing
    days. A weekly window has a point for every day that moved it enough
    (cycles.PART_PCT), like a five-hour one, not one per week.

    Independent meters may finish on different days. Keep them separate so
    an absent group cannot look like a quota cut.
    """
    today = iso(time.time())[:10]
    since = iso(ts(today + "T00:00:00Z") - (days - 1) * 86400) if days else ""
    rows = db.fetchall(
        """SELECT c.plan_id, c.k, c.end_at, c.closed, c.pct_clean, c.cost_clean,
                  c.tok_in, c.tok_cache_read, c.tok_cache_write, c.tok_out, c.model_mix, c.parts,
                  CASE WHEN ? OR a.id IS NOT NULL THEN 1 ELSE 0 END AS visible,
                  a.id AS account_id, cp.id AS period_id, cp.started_at, cp.ended_at, cp.price_micros, cp.period_months
           FROM quota_cycles c JOIN sub_plans p ON p.id=c.plan_id AND p.provider=c.provider
           LEFT JOIN credentials a ON a.id=c.credential_id AND (? OR a.donated_by=?)
           LEFT JOIN credential_plans cp ON cp.id=(
               SELECT h.id FROM credential_plans h WHERE h.credential_id=a.id AND h.plan_id=c.plan_id
               AND h.started_at<=c.end_at AND (h.ended_at IS NULL OR c.end_at<h.ended_at)
               ORDER BY h.started_at DESC, h.id DESC LIMIT 1)
           WHERE c.clean=1 AND c.pct_clean>=? AND c.end_at>=? AND c.end_at<=?
           ORDER BY c.end_at, c.id""",
        (int(is_admin), int(is_admin), user_id, MIN_CLEAN_PCT, since, today + "T23:59:59Z"))
    meters: dict[tuple[int, str], list] = {}
    for c in rows:
        meters.setdefault((c["plan_id"], c["k"]), []).append(c)
    tiers: dict[int, list] = {}
    for (plan_id, k), group in meters.items():
        series = _history_series(group, since)
        if series and series[0]["points"]:
            tiers.setdefault(plan_id, []).append({
                "k": k, "label": window_label(k), "series": series, "accounts": _account_history(group, since),
            })
    return {"tiers": tiers, "today": today, "threshold": changes.MIN_CHANGE}


def page(user_id: int, is_admin: bool, days: int = 30) -> dict:
    from ..sources import PROVIDER_LABELS

    since = iso(time.time() - days * 86400)
    cycles = db.fetchall(f"SELECT {_CYCLE_COLUMNS} FROM quota_cycles WHERE end_at>=?", (since,))
    plans = {int(p["id"]): p for p in catalog.plans()}
    rows = db.fetchall(
        """SELECT c.id, c.label, c.disabled, c.donated_by, c.extra, c.created_at, s.type FROM credentials c JOIN sources s ON s.id=c.source_id
           WHERE c.id IN (SELECT credential_id FROM credential_plans)
              OR c.id IN (SELECT DISTINCT credential_id FROM quota_readings)
              OR c.id IN (SELECT credential_id FROM quota_cycles WHERE credential_id IS NOT NULL)
           ORDER BY s.type, c.id"""
    )
    if not is_admin:
        rows = [r for r in rows if int(r["donated_by"] or 0) == int(user_id)]
    ids = [int(r["id"]) for r in rows]
    marks = ",".join("?" * len(ids)) or "NULL"
    account_plans = {int(r["credential_id"]): r for r in db.fetchall(
        f"SELECT * FROM credential_plans WHERE ended_at IS NULL AND credential_id IN ({marks})", tuple(ids))}
    realized = {int(r["credential_id"]): r for r in db.fetchall(
        f"""SELECT credential_id, SUM({PLAN_COST}) AS cost, MIN(created_at) AS first,
                   SUM(CASE WHEN pricing_known=0 AND total_tokens>0 THEN 1 ELSE 0 END) AS unpriced FROM usage_events
            WHERE credential_id IN ({marks}) AND created_at>=? AND {PLAN_USAGE} GROUP BY credential_id""", (*ids, since))}
    owners = {}
    if is_admin:
        donors = sorted({int(r["donated_by"]) for r in rows if r["donated_by"]})
        if donors:
            owners = {int(u["id"]): u["email"] for u in db.fetchall(
                f"SELECT id, email FROM users WHERE id IN ({','.join('?' * len(donors))})", tuple(donors))}

    by_account: dict[int, list] = {}
    by_tier: dict[int, list] = {}
    for c in cycles:
        if c["credential_id"] is not None:
            by_account.setdefault(int(c["credential_id"]), []).append(c)
        if c["plan_id"] in plans and plans[c["plan_id"]]["provider"] == c["provider"]:
            by_tier.setdefault(int(c["plan_id"]), []).append(c)

    out_accounts = []
    for row in rows:
        cid = int(row["id"])
        try:
            extra = accounts.cred_extra(row)
        except Exception:
            extra = {}
        latest = db.fetchone("SELECT taken_at, windows FROM quota_readings WHERE credential_id=? ORDER BY taken_at DESC, id DESC LIMIT 1",
                             (cid,))
        current = {w["k"]: w for w in json.loads(latest["windows"] if latest else "[]")}
        for win in current.values():
            if win.get("reset") and win["reset"] <= time.time():
                # A window past its reset has started over (as the pool badge shows it).
                win.update(pct=0.0, reset=None)
        own_cycles = by_account.get(cid, [])
        account_plan = account_plans.get(cid)
        # Capacity is the current plan's: cycles from before an upgrade belong to the old tier.
        detected = account_plan["detected"] if account_plan is not None else ""
        own_cycles = [c for c in own_cycles if same_plan(c["plan"], detected)
                      and (account_plan is None or c["plan_id"] == account_plan["plan_id"])]
        spans = _spans(own_cycles)
        keys = list(dict.fromkeys([*current, *(c["k"] for c in own_cycles)]))
        caps = {}
        windows = []
        for k in keys:
            mine = [c for c in own_cycles if c["k"] == k]
            cap = capacity(mine)
            rolling = any(c["rolling"] for c in mine)
            if cap is not None:
                caps[k] = {**cap, "rolling": rolling}
            now_w = current.get(k, {})
            if now_w.get("span"):
                spans.setdefault(k, int(now_w["span"]))
            windows.append({"k": k, "label": window_label(k), "span": now_w.get("span") or spans.get(k),
                            "pct": now_w.get("pct"), "reset_at": now_w.get("reset"), "rolling": rolling,
                            "capacity": cap})
        plan = plans.get(int(account_plan["plan_id"])) if account_plan is not None and account_plan["plan_id"] else None
        cost = catalog.monthly_cost(account_plan, plan)
        possible, _ = _possible(caps, spans)
        use = realized.get(cid)
        used = int(use["cost"] or 0) if use else 0
        # Use over the range as a monthly rate; an account added (or first used) since counts from then, a day at least.
        start = min(ts(row["created_at"]), ts(use["first"]) if use else math.inf)
        scale = MONTH / max(86400, min(days * 86400, time.time() - start))
        used_month = round(used * scale)
        resets, bonus = _bonus(own_cycles, caps, spans, since)
        offered = _offered(own_cycles, spans, since)
        # Bonus quota could be used on top of the plan's own.
        available = possible + round((bonus + offered) * scale) if possible is not None else None
        # Rises outside Fuse are gross; small falls between them net out of pct_total.
        moved = sum(max(c["pct_total"], c["offsite_pct"]) for c in own_cycles)
        out_accounts.append({
            "id": cid,
            "name": _account_name(row, extra),
            "own": int(row["donated_by"] or 0) == int(user_id),
            "owner": owners.get(int(row["donated_by"] or 0)) if is_admin else None,
            "provider": row["type"],
            "provider_label": PROVIDER_LABELS.get(row["type"], row["type"]),
            "disabled": bool(row["disabled"]),
            "read_at": latest["taken_at"] if latest else None,
            "changes": [{**e, "label": window_label(e["k"])} for e in changes.history(cid)],
            "plan": {
                "plan_id": int(plan["id"]) if plan else None,
                "label": plan["label"] if plan else None,
                "detected": account_plan["detected"] if account_plan is not None else "",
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
                "unpriced": int(use["unpriced"]) if use else 0,
                "realized_usd": _usd(used), "cost_usd": _usd(cost), "possible_usd": _usd(possible),
                "value_per_dollar": _ratio(possible, cost), "realized_month_usd": _usd(used_month),
                "realized_per_dollar": _ratio(used_month, cost), "utilization": _ratio(used_month, available),
                "available_usd": _usd(available), "bonus_resets": resets, "bonus_usd": _usd(bonus), "offer_usd": _usd(offered),
            },
            "offsite_share": _ratio(sum(c["offsite_pct"] for c in own_cycles), moved),
            "unmetered_share": _ratio(sum(c["unmetered"] for c in own_cycles), sum(c["events"] for c in own_cycles)),
        })

    def tier_caps(tier_cycles: list) -> dict:
        caps = {}
        for k in dict.fromkeys(c["k"] for c in tier_cycles):
            mine = [c for c in tier_cycles if c["k"] == k]
            cap = capacity(mine)
            if cap is not None:
                caps[k] = {**cap, "rolling": any(c["rolling"] for c in mine)}
        return caps

    # A tier nobody measured in the range (the plan an account upgraded from,
    # a plan no account has any more) keeps its last measured stretch of the
    # range's length, dated by its last cycle, so tiers stay comparable.
    measured_through: dict[int, str] = {}
    missing = [pid for pid in plans if not tier_caps(by_tier.get(pid, []))]
    if missing:
        older: dict[int, list] = {}
        for c in db.fetchall(
                f"""SELECT {_CYCLE_COLUMNS} FROM quota_cycles WHERE end_at<? AND pct_clean>=?
                    AND plan_id IN ({','.join('?' * len(missing))}) ORDER BY end_at DESC""",
                (since, MIN_CLEAN_PCT, *missing)):
            if plans[c["plan_id"]]["provider"] == c["provider"]:
                older.setdefault(int(c["plan_id"]), []).append(c)
        for plan_id, old in older.items():
            start = iso(ts(old[0]["end_at"]) - days * 86400)
            by_tier[plan_id] = [c for c in old if c["end_at"] >= start]
            measured_through[plan_id] = old[0]["end_at"]

    tiers = []
    for plan_id, tier_cycles in by_tier.items():
        plan = plans.get(plan_id)
        if plan is None:
            continue
        caps = tier_caps(tier_cycles)
        cost = catalog.monthly_cost(None, plan)
        spans = _spans(tier_cycles)
        possible, possible_tokens = _possible(caps, spans)
        tiers.append({
            "plan_id": plan_id, "provider": plan["provider"], "provider_label": PROVIDER_LABELS.get(plan["provider"], plan["provider"]),
            "tier": plan["tier"], "label": plan["label"],
            "inferred": plan["origin"] == "seed" and plan["provider"] == "chatgpt" and plan["tier"].startswith("pro_"),
            "monthly_usd": _usd(cost), "confirmed": bool(plan["confirmed"]),
            "accounts": len({c["credential_id"] for c in tier_cycles if c["credential_id"] is not None}),
            "windows": {k: {**cap, "label": window_label(k), "span": spans.get(k)} for k, cap in caps.items()},
            "by_window": by_window(caps),
            "models": _by_model([c for c in tier_cycles if is_admin or c["credential_id"] in ids], spans, plan["provider"], plan["tier"]),
            "peak_factor": rules.PEAK[plan["provider"]][1] if plan["provider"] in rules.PEAK else None,
            "possible_usd": _usd(possible), "possible_tokens": possible_tokens, "value_per_dollar": _ratio(possible, cost),
            "published": catalog.published(plan), "measured_through": measured_through.get(plan_id),
        })

    if not is_admin:
        # Tier figures are per 100% of a window; what the donors behind them sent stays theirs.
        for t in tiers:
            for w in t["windows"].values():
                for key in _DONOR_FIELDS:
                    w.pop(key, None)

    # A disabled account is not part of what the subscriptions cost or could deliver now.
    active = [a for a in out_accounts if not a["disabled"]]
    priced = [a for a in active if a["month"]["cost_usd"]]
    both = [a for a in priced if a["month"]["possible_usd"] is not None]
    measured = [a for a in active if a["month"]["possible_usd"] is not None]
    cost_all = sum(a["month"]["cost_usd"] for a in priced)
    return {
        "days": days,
        "admin": is_admin,
        "accounts": out_accounts,
        "tiers": sorted(tiers, key=lambda t: (t["provider"], t["monthly_usd"] or 0)),
        "totals": {
            "cost_usd": round(cost_all, 2),
            "realized_usd": round(sum(a["month"]["realized_usd"] or 0 for a in out_accounts), 2),
            "possible_usd": round(sum(a["month"]["possible_usd"] for a in measured), 2),
            "value_per_dollar": _ratio(sum(a["month"]["possible_usd"] for a in both),
                                       sum(a["month"]["cost_usd"] for a in both)),
            "realized_per_dollar": _ratio(sum(a["month"]["realized_month_usd"] for a in priced), cost_all),
            "utilization": _ratio(sum(a["month"]["realized_month_usd"] for a in measured),
                                  sum(a["month"]["available_usd"] for a in measured)),
        },
        "offers": [{"provider": o.provider, "label": o.label, "factor": o.factor, "models": o.models, "url": o.url,
                    "start": o.starts_at, "end": o.ends_at}
                   for o in rules.offers() if o.starts_at <= iso(time.time())],
        "catalog": [{"id": int(p["id"]), "provider": p["provider"], "tier": p["tier"], "label": p["label"],
                     "monthly_usd": _usd(catalog.monthly_cost(None, p)), "confirmed": bool(p["confirmed"])}
                    for p in plans.values()],
    }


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
            series.setdefault(win["k"], []).append([t, win["pct"]])
    hourly = [[int(ts(r["hour"] + ":00:00Z")), _usd(int(r["cost"] or 0)), int(r["tokens"] or 0)] for r in db.fetchall(
        f"""SELECT SUBSTR(created_at, 1, 13) AS hour, SUM({PLAN_COST}) AS cost, SUM(total_tokens) AS tokens
           FROM usage_events WHERE credential_id=? AND created_at>=? AND created_at<? AND {PLAN_USAGE}
           GROUP BY SUBSTR(created_at, 1, 13) ORDER BY hour""",
        (cred_id, start, end))]
    cycles = db.fetchall(
        f"SELECT {_CYCLE_COLUMNS} FROM quota_cycles WHERE credential_id=? AND end_at>=? AND start_at<? ORDER BY end_at DESC",
        (cred_id, start, end))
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
            "capacity_usd": _usd(round(c["cost_clean"] * 100 / c["pct_clean"])) if c["pct_clean"] >= MIN_CLEAN_PCT else None,
            "events": c["events"], "unmetered": c["unmetered"], "offsite_pct": c["offsite_pct"],
            "peak_share": c["peak_share"], "plan": c["plan"], "start_kind": c["start_kind"], "reset_pct": c["reset_pct"],
            "offer_usd": _usd(c["cost_offer"]),
        } for c in cycles if c["pct_total"] or c["events"]],
        "periods": [{"detected": p["detected"], "plan_id": p["plan_id"], "started_at": p["started_at"], "ended_at": p["ended_at"]}
                    for p in db.fetchall("SELECT * FROM credential_plans WHERE credential_id=? ORDER BY started_at, id", (cred_id,))],
        "usage": reports.breakdown(cred_id, start, end, plan_only=True),
        "reports": [reports.compare(r, reports.breakdown(cred_id, r["period_start"], r["period_end"]))
                    for r in reports.reports(cred_id)],
    }
