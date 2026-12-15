"""Fuse's own count of an account's usage, shaped like a provider's usage
page, and the figures a provider reported for the same period beside it.

breakdown() sums the account's usage_events over a period: requests, input
(prompt minus cache reads and writes), prompt (all input), cache reads,
cache writes, output, total tokens and API-equivalent cost, per model and per
day. A provider report is what the
provider showed for a period: typed in from its dashboard by the account's
owner or an admin (source "manual"), or read from its API (source "api",
app/plan_usage/fetch.py). compare() matches full model names first, allowing
a bare name to match a qualified name only when unambiguous.
"""

from __future__ import annotations

import json
import math

from .. import db
from .cycles import PLAN_USAGE

METRICS = ("requests", "input", "prompt", "cache_read", "cache_write", "output", "tokens", "cost_usd")


def _usd(micros: int) -> float:
    """Round half up to four decimal places, after summing integer micros."""
    return (micros + 50) // 100 / 10_000


def breakdown(cred_id: int, start: str, end: str, *, plan_only: bool = False) -> dict:
    """The provider's report covers both lanes. Plan valuation does not."""
    where = "credential_id=? AND created_at>=? AND created_at<?"
    if plan_only:
        where += f" AND {PLAN_USAGE}"
    rows = db.fetchall(
        f"""SELECT model, SUM(count_request) AS requests,
                  SUM(CASE WHEN request_status='success' THEN count_request ELSE 0 END) AS ok,
                  SUM(prompt_tokens) AS prompt, SUM(cached_tokens) AS cached, SUM(cache_write_tokens) AS written,
                  SUM(output_tokens) AS output, SUM(reasoning_tokens) AS reasoning, SUM(total_tokens) AS total,
                  SUM(estimated_cost_micros) AS cost,
                  SUM(CASE WHEN pricing_known=0 AND total_tokens>0 THEN 1 ELSE 0 END) AS unpriced
           FROM usage_events WHERE {where} GROUP BY model""",
        (cred_id, start, end),
    )
    models = []
    for r in rows:
        prompt, cached, written = int(r["prompt"] or 0), int(r["cached"] or 0), int(r["written"] or 0)
        models.append({
            "model": r["model"] or "", "requests": int(r["requests"] or 0), "ok": int(r["ok"] or 0),
            "input": max(prompt - cached - written, 0), "prompt": prompt, "cache_read": cached, "cache_write": written,
            "output": int(r["output"] or 0), "reasoning": int(r["reasoning"] or 0), "tokens": int(r["total"] or 0),
            "cost_usd": _usd(int(r["cost"] or 0)), "unpriced": int(r["unpriced"] or 0),
        })
    models.sort(key=lambda m: -m["cost_usd"])
    totals = {key: sum(m[key] for m in models) for key in ("requests", "ok", "input", "prompt", "cache_read", "cache_write",
                                                           "output", "reasoning", "tokens", "unpriced")}
    totals["cost_usd"] = _usd(sum(int(r["cost"] or 0) for r in rows))
    daily = [{"day": r["day"], "cost_usd": _usd(int(r["cost"] or 0)), "tokens": int(r["tokens"] or 0),
              "requests": int(r["requests"] or 0)} for r in db.fetchall(
        f"""SELECT SUBSTR(created_at, 1, 10) AS day, SUM(estimated_cost_micros) AS cost, SUM(total_tokens) AS tokens,
                  SUM(count_request) AS requests
           FROM usage_events WHERE {where}
           GROUP BY SUBSTR(created_at, 1, 10) ORDER BY day""", (cred_id, start, end))]
    return {"start": start, "end": end, "totals": totals, "models": models, "daily": daily}


def _figures(raw) -> dict:
    """A report row's numbers; blanks stay None (not reported)."""
    out = {}
    raw = raw if isinstance(raw, dict) else {}
    for key in METRICS:
        value = raw.get(key)
        try:
            number = float(value) if value not in (None, "") and not isinstance(value, bool) else None
        except (TypeError, ValueError, OverflowError):
            number = None
        if number is not None and not math.isfinite(number):
            number = None
        out[key] = None if number is None or number < 0 else (round(number, 4) if key == "cost_usd" else int(number))
    return out


def save(cred_id: int, user_id: int | None, start: str, end: str, totals: dict, models: list, *,
         source: str = "manual") -> int:
    """Store a report. A fresh API read replaces the last one for the same period."""
    if source != "api":
        models = models[:100]
    name_limit = 512 if source == "api" else 200
    rows = [{"model": str(m.get("model") or "").strip()[:name_limit], **_figures(m)} for m in models
            if isinstance(m, dict) and str(m.get("model") or "").strip()]
    with db.tx() as conn:
        if source == "api":
            conn.execute("DELETE FROM provider_reports WHERE credential_id=? AND source='api' AND period_start=? AND period_end=?",
                         (cred_id, start, end))
        cur = conn.execute(
            """INSERT INTO provider_reports (credential_id, period_start, period_end, totals, models, created_by, created_at, source)
               VALUES (?,?,?,?,?,?,?,?)""",
            (cred_id, start, end, json.dumps(_figures(totals)), json.dumps(rows), user_id, db.now(), source),
        )
        return int(cur.lastrowid)


def delete(cred_id: int, report_id: int) -> None:
    db.execute("DELETE FROM provider_reports WHERE id=? AND credential_id=?", (report_id, cred_id))


def _delta(fuse, reported) -> dict:
    return {"fuse": fuse, "reported": reported,
            "diff": None if reported is None or fuse is None else round(fuse - reported, 4),
            "pct": None if not reported or fuse is None else round((fuse - reported) * 100 / reported, 1)}


def _by_model(models: list) -> tuple[dict, dict]:
    """Group duplicate full names. A partial sum is not a reported metric."""
    grouped, unique = {}, {}
    for m in models:
        name = m["model"].strip().lower().replace(" ", "-")
        if name not in grouped:
            grouped[name] = dict(m)
            slug = name.rsplit("/", 1)[-1]
            unique[slug] = name if slug not in unique else None
            continue
        slot = grouped[name]
        for key in METRICS:
            a, b = slot.get(key), m.get(key)
            slot[key] = a + b if a is not None and b is not None else None
    return grouped, unique


def compare(report, fuse: dict) -> dict:
    """The report's figures against Fuse's for its period, per metric."""
    totals = _figures(json.loads(report["totals"] or "{}"))
    reported, their_slugs = _by_model(json.loads(report["models"] or "[]"))
    ours, our_slugs = _by_model(fuse["models"])
    rows = []
    for name, m in reported.items():
        mine = ours.pop(name, None)
        slug = name.rsplit("/", 1)[-1]
        candidate = our_slugs.get(slug)
        if mine is None and candidate and their_slugs.get(slug) and slug in (name, candidate):
            mine = ours.pop(candidate, None)
        # An ambiguous match is unknown, not evidence that Fuse saw zero.
        missing = None if slug in our_slugs and (not candidate or not their_slugs.get(slug)) else 0
        rows.append({"model": m["model"], "matched": mine is not None,
                     **{key: _delta(mine[key] if mine else missing, m.get(key)) for key in METRICS}})
    for mine in ours.values():
        rows.append({"model": mine["model"], "matched": False, **{key: _delta(mine[key], None) for key in METRICS}})
    return {
        "id": int(report["id"]), "start": report["period_start"], "end": report["period_end"],
        "created_at": report["created_at"], "source": report["source"],
        "totals": {key: _delta(fuse["totals"][key], totals[key]) for key in METRICS},
        "models": rows,
    }


def reports(cred_id: int) -> list:
    # A newly saved comparison can cover a period older than the daily feed.
    return db.fetchall("SELECT * FROM provider_reports WHERE credential_id=? ORDER BY id DESC LIMIT 60",
                       (cred_id,))
