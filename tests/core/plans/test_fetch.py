"""Provider usage figures: Z.AI's UTC+8 hours land on the right UTC days,
NanoGPT's buckets map to report metrics, and the daily job reads each closed
day once."""

import asyncio
from datetime import datetime, timedelta, timezone

from app import db
from app.plan_usage import fetch, reports
from tests.core.plans._support import account, event

UTC = timezone.utc


def test_zai_hours_are_utc8_and_only_the_asked_range_counts():
    start, end = datetime(2026, 12, 9, tzinfo=UTC), datetime(2026, 12, 10, tzinfo=UTC)
    data = {
        "x_time": ["2026-12-09 07:00", "2026-12-09 08:00", "2026-12-10 07:00", "2026-12-10 08:00"],
        "modelCallCount": [5, 7, 11, 13],
        "modelDataList": [{"modelName": "GLM-5.4", "tokensUsage": [100, 200, 300, 400]},
                          {"modelName": "GLM-5.3-Flash", "tokensUsage": [0, 0, 50, 0]}],
    }
    got = fetch.parse_zai([(start, end, data)])
    # 08:00 on Dec 9 in UTC+8 is midnight UTC; 08:00 on Dec 10 is the next UTC day.
    assert got == {"totals": {"requests": 7 + 11, "tokens": 200 + 300 + 50},
                   "models": [{"model": "GLM-5.4", "tokens": 500}, {"model": "GLM-5.3-Flash", "tokens": 50}]}
    assert fetch.parse_zai([(start, end, {"x_time": ["2026-12-09"]})]) is None


def test_nanogpt_buckets_become_report_metrics():
    got = fetch.parse_nanogpt({"totals": {"requests": 3, "inputTokens": 900, "outputTokens": 100, "totalTokens": 1000, "costUsd": 0.5},
                               "byModel": [{"model": "GPT-4.1 mini", "requests": 3, "inputTokens": 900, "outputTokens": 100,
                                            "totalTokens": 1000, "costUsd": 0.5}]})
    assert got["totals"] == {"requests": 3, "prompt": 900, "output": 100, "tokens": 1000, "cost_usd": 0.5}
    assert got["models"][0]["model"] == "GPT-4.1 mini"


def test_provider_figures_meet_fuse_by_model_name_and_total_tokens(fresh_db):
    uid, cred = account("zai")
    now = datetime.now(UTC)
    start = (now - timedelta(days=4)).strftime("%Y-%m-%dT00:00:00Z")
    end = now.strftime("%Y-%m-%dT23:59:59Z")
    db.execute("INSERT INTO usage_events (user_id, credential_id, model, prompt_tokens, cached_tokens, output_tokens, total_tokens,"
               " estimated_cost_micros, pricing_known, usage_status, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
               (uid, cred, "glm-5.4", 1000, 800, 100, 1100, 10, 1, "complete", (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")))
    rid = reports.save(cred, None, start, end, {"requests": 1, "tokens": 1000}, [{"model": "GLM-5.4", "tokens": 1000}], source="api")
    reports.save(cred, None, start, end, {"requests": 1, "tokens": 1100}, [{"model": "GLM-5.4", "tokens": 1100}], source="api")
    (report,) = db.fetchall("SELECT * FROM provider_reports WHERE credential_id=?", (cred,))
    assert report["id"] != rid
    got = reports.compare(report, reports.breakdown(cred, start, end))
    assert got["models"][0]["matched"] and got["models"][0]["tokens"]["pct"] == 0.0
    assert got["totals"]["prompt"]["reported"] is None and got["totals"]["prompt"]["fuse"] == 1000


def test_the_daily_job_reads_each_closed_day_once_and_backs_off(fresh_db, monkeypatch):
    _, cred = account("zai")
    calls = []

    async def fake(row, extra, start, end):
        calls.append(start.date())
        return {"totals": {"tokens": 1}, "models": []}, ""

    monkeypatch.setitem(fetch.ADAPTERS, "zai", fake)
    monkeypatch.setattr(fetch, "_failed", {})
    asyncio.run(fetch.fetch_due())
    asyncio.run(fetch.fetch_due())
    today = datetime.now(UTC).date()
    assert calls == [today - timedelta(days=d) for d in range(fetch.BACKFILL_DAYS, 0, -1)]

    async def broken(row, extra, start, end):
        calls.append("broken")
        return None, "nope"

    db.execute("DELETE FROM provider_reports WHERE credential_id=?", (cred,))
    monkeypatch.setitem(fetch.ADAPTERS, "zai", broken)
    asyncio.run(fetch.fetch_due())
    asyncio.run(fetch.fetch_due())
    assert calls.count("broken") == 1
