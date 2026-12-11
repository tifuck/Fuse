"""Fuse's own count of an account's usage, shaped like a provider's usage
page, and the figures a provider reported for the same period beside it.

breakdown() sums the account's usage_events over a period: requests, input
(prompt minus cache reads and writes), prompt (all input), cache reads,
cache writes, output, total tokens and API-equivalent cost, per model and per
day. A provider report is what the
provider showed for a period: typed in from its dashboard by the account's
owner or an admin (source "manual"), or read from its API (source "api",
app/plan_usage/fetch.py). compare() lines the two up by model, matching on
the name after the last "/" with spaces as hyphens, case aside, so
"opencode_go/kimi-k3.1-pro" meets "kimi-k3.1-pro" and "GLM-5.4" meets
"glm-5.4".
"""

from __future__ import annotations

import json
import math

from .. import db

METRICS = ("requests", "input", "prompt", "cache_read", "cache_write", "output", "tokens", "cost_usd")


def _model_key(name) -> str:
    return str(name or "").strip().lower().rsplit("/", 1)[-1].replace(" ", "-")


def breakdown(cred_id: int, start: str, end: str) -> dict:
    """Fuse's figures for created_at in [start, end)."""
    rows = db.fetchall(
        """SELECT model, SUM(count_request) AS requests,
                  SUM(CASE WHEN request_status='success' THEN count_request ELSE 0 END) AS ok,
                  SUM(prompt_tokens) AS prompt, SUM(cached_tokens) AS cached, SUM(cache_write_tokens) AS written,
                  SUM(output_tokens) AS output, SUM(reasoning_tokens) AS reasoning, SUM(total_tokens) AS total,
                  SUM(estimated_cost_micros) AS cost,
                  SUM(CASE WHEN pricing_known=0 AND total_tokens>0 THEN 1 ELSE 0 END) AS unpriced
           FROM usage_events WHERE credential_id=? AND created_at>=? AND created_at<? GROUP BY model""",
        (cred_id, start, end),
    )
    models = []
    for r in rows:
        prompt, cached, written = int(r["prompt"] or 0), int(r["cached"] or 0), int(r["written"] or 0)
        models.append({
            "model": r["model"] or "", "requests": int(r["requests"] or 0), "ok": int(r["ok"] or 0),
            "input": max(prompt - cached - written, 0), "prompt": prompt, "cache_read": cached, "cache_write": written,
            "output": int(r["output"] or 0), "reasoning": int(r["reasoning"] or 0), "tokens": int(r["total"] or 0),
            "cost_usd": round(int(r["cost"] or 0) / 1e6, 4), "unpriced": int(r["unpriced"] or 0),
        })
    models.sort(key=lambda m: -m["cost_usd"])
    totals = {key: sum(m[key] for m in models) for key in ("requests", "ok", "input", "prompt", "cache_read", "cache_write",
                                                           "output", "reasoning", "tokens", "unpriced")}
    totals["cost_usd"] = round(sum(m["cost_usd"] for m in models), 4)
    daily = [{"day": r["day"], "cost_usd": round(int(r["cost"] or 0) / 1e6, 4), "tokens": int(r["tokens"] or 0),
              "requests": int(r["requests"] or 0)} for r in db.fetchall(
        """SELECT SUBSTR(created_at, 1, 10) AS day, SUM(estimated_cost_micros) AS cost, SUM(total_tokens) AS tokens,
                  SUM(count_request) AS requests
           FROM usage_events WHERE credential_id=? AND created_at>=? AND created_at<?
           GROUP BY SUBSTR(created_at, 1, 10) ORDER BY day""", (cred_id, start, end))]
    return {"start": start, "end": end, "totals": totals, "models": models, "daily": daily}


def _figures(raw) -> dict:
    """A report row's numbers; blanks stay None (not reported)."""
    out = {}
    raw = raw if isinstance(raw, dict) else {}
    for key in METRICS:
        value = raw.get(key)
        try:
            number = float(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            number = None
        if number is not None and not math.isfinite(number):
            number = None
        out[key] = None if number is None or number < 0 else (round(number, 4) if key == "cost_usd" else int(number))
    return out


def save(cred_id: int, user_id: int | None, start: str, end: str, totals: dict, models: list, *,
         source: str = "manual") -> int:
    """Store a report. A fresh API read replaces the last one for the same period."""
    rows = [{"model": str(m.get("model") or "").strip()[:200], **_figures(m)} for m in models[:100]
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


def compare(report, fuse: dict) -> dict:
    """The report's figures against Fuse's for its period, per metric."""
    totals = _figures(json.loads(report["totals"] or "{}"))
    reported_models = json.loads(report["models"] or "[]")
    ours: dict[str, dict] = {}
    for m in fuse["models"]:
        slot = ours.setdefault(_model_key(m["model"]), {key: 0 for key in METRICS})
        for key in METRICS:
            slot[key] += m[key]
    rows = []
    for m in reported_models:
        mine = ours.pop(_model_key(m["model"]), None)
        rows.append({"model": m["model"], "matched": mine is not None,
                     **{key: _delta(mine[key] if mine else 0, m.get(key)) for key in METRICS}})
    for key_name, mine in ours.items():
        rows.append({"model": key_name, "matched": False, **{key: _delta(mine[key], None) for key in METRICS}})
    return {
        "id": int(report["id"]), "start": report["period_start"], "end": report["period_end"],
        "created_at": report["created_at"], "source": report["source"],
        "totals": {key: _delta(fuse["totals"][key], totals[key]) for key in METRICS},
        "models": rows,
    }


def reports(cred_id: int) -> list:
    return db.fetchall("SELECT * FROM provider_reports WHERE credential_id=? ORDER BY period_start DESC, id DESC LIMIT 60",
                       (cred_id,))
