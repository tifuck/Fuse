"""Sustained changes in the value of a particular account's quota meter.

Observations are disjoint stretches of the meter, not requests or polls.
Compare contiguous runs only. A changed workload starts a new baseline; it
isn't evidence of a quota change. The dated log lives outside rebuilt cycles
(like deployment history) and contains aggregates, not request or model data.
"""

from __future__ import annotations

import json
from statistics import median

from .. import db

DAY = 86400
MIN_MOVE = 15  # percentage points; integer meter rounding alone can cost a point
MIN_REQUESTS = 5
BASELINE = 5
MIN_CHANGE = 0.15
MAX_SCATTER = 0.08


def observation(measured: dict, start: int, end: int, span: int) -> dict | None:
    m = measured
    if (not m["complete"] or m["offsite_pct"] or m["events"] < MIN_REQUESTS or not m["cost_clean"]
            or m["pct_clean"] < MIN_MOVE):
        return None
    counts = [m[k] for k in ("tok_in", "tok_cache_read", "tok_cache_write", "tok_out")]
    tokens = sum(counts)
    cost = m["cost_clean"]
    return {
        "start": start, "end": end, "span": span, "events": m["events"], "pct": m["pct_clean"],
        "usd": cost / (10_000 * m["pct_clean"]), "tokens": tokens * 100 / m["pct_clean"],
        "models": {name: v / cost for name, v in json.loads(m["model_mix"]).items()},
        "shares": [n / tokens for n in counts], "reasoning": m["tok_reasoning"] / tokens,
        "price": cost / tokens, "size": tokens / m["events"], "peak": m["peak_share"] or 0,
    }


def _matched(a: dict, b: dict) -> bool:
    return (a["span"] == b["span"] and a["models"].keys() == b["models"].keys()
            and sum(abs(v - b["models"][k]) for k, v in a["models"].items()) <= 0.12
            and sum(abs(x - y) for x, y in zip(a["shares"], b["shares"])) <= 0.12
            and abs(a["reasoning"] - b["reasoning"]) <= 0.04 and abs(a["peak"] - b["peak"]) <= 0.05
            and abs(a["price"] / b["price"] - 1) <= 0.08 and 0.75 <= a["size"] / b["size"] <= 1.33)


def _shift(before: list, after: list) -> dict | None:
    """The entire new band has to clear the old one, in both units. Never
    infer a change from a single large request, API repricing or a noisy tail."""
    if not all(_matched(s, before[0]) for s in before + after):
        return None
    result = {}
    for field in ("usd", "tokens"):
        a, b = [s[field] for s in before], [s[field] for s in after]
        old, new = median(a), median(b)
        if (abs(new / old - 1) < MIN_CHANGE - 1e-9
                or any(abs(v / old - 1) > MAX_SCATTER for v in a)
                or any(abs(v / new - 1) > MAX_SCATTER for v in b)
                or not (max(b) <= min(a) * 0.90 or min(b) >= max(a) * 1.10)):
            return None
        result[field] = [round(old, 4), round(new, 4)] if field == "usd" else [round(old), round(new)]
        if field == "usd":
            result["percent"] = round((new / old - 1) * 100, 1)
        elif (new > old) != (result["percent"] > 0):
            return None
    return result


def detect(samples: list, *, exclusive: bool, now: float, since: int = 0) -> dict | None:
    """Require more replication where traffic outside Fuse is possible. An
    invalid stretch breaks the chain; the most recent evidence must be fresh."""
    count, duration = (3, DAY) if exclusive else (5, 2 * DAY)
    tail = []
    for s in reversed(samples):
        if not s or s["start"] < since:
            break
        if tail and not 0 <= tail[-1]["start"] - s["end"] <= 3 * DAY:
            break
        tail.append(s)
    if len(tail) < BASELINE + count or not 0 <= now - tail[0]["end"] <= 2 * DAY:
        return None
    tail.reverse()
    for split in range(len(tail) - count, BASELINE - 1, -1):
        if tail[-1]["end"] - tail[split]["end"] < duration:
            continue
        # Check the boundary before doing any work proportional to the tail.
        if 0.90 < tail[split]["usd"] / tail[split - 1]["usd"] < 1.10:
            continue
        first = split - BASELINE
        while first and tail[split - 1]["end"] - tail[first]["end"] < DAY:
            first -= 1
        if tail[split - 1]["end"] - tail[first]["end"] < DAY:
            break
        before, after = tail[first:split], tail[split:]
        shift = _shift(before, after)
        if shift:
            return {**shift, "from": after[0]["start"], "through": after[-1]["end"],
                    "baseline": len(before), "samples": len(after), "requests": sum(s["events"] for s in after),
                    "points": round(sum(s["pct"] for s in after), 1)}
    return None


def histories(ids, conn=None) -> dict[int, list[dict]]:
    result = {cid: [] for cid in ids}
    if not result:
        return result
    where = " OR ".join("key LIKE ?" for _ in result)
    sql = f"SELECT key, value FROM schema_meta WHERE {where} ORDER BY key DESC"
    args = tuple(f"plan-change:{cid}:%" for cid in result)
    rows = conn.execute(sql, args).fetchall() if conn else db.fetchall(sql, args)
    for row in rows:
        cid = int(row["key"].split(":", 2)[1])
        result[cid].append(json.loads(row["value"]))
    return result


def history(cred_id: int, conn=None) -> list[dict]:
    return histories([cred_id], conn)[cred_id]


def record(conn, cred_id: int, period, series: dict, now: float) -> None:
    if not series or not period["plan_id"]:
        return
    # Serialize with another rebuild and a concurrent tier edit. The period
    # and first changed stretch identify the event, not the time of the job.
    current = conn.execute("""SELECT cp.id, cp.fuse_only, p.label FROM credential_plans cp
                              JOIN sub_plans p ON p.id=cp.plan_id WHERE cp.id=? AND cp.ended_at IS NULL
                              AND cp.plan_id=?""" + db.for_update(conn), (period["id"], period["plan_id"])).fetchone()
    if not current:
        return
    previous = history(cred_id, conn)
    for k, samples in series.items():
        since = max((e["from"] for e in previous if e["k"] == k and e["period"] == period["id"]), default=0)
        change = detect(samples, exclusive=bool(current["fuse_only"]), now=now, since=since)
        if change:
            key = f"plan-change:{cred_id}:{change['from']}:{period['id']}:{k}"
            entry = {**change, "k": k, "period": period["id"], "plan": current["label"], "recorded": int(now)}
            conn.execute("INSERT INTO schema_meta(key, value) VALUES (?, ?)", (key, json.dumps(entry)))
