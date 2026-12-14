"""Provider usage figures: Z.AI's UTC+8 hours land on the right UTC days,
NanoGPT's buckets map to report metrics, and the daily job reads each closed
day once."""

import asyncio
from datetime import datetime, timedelta, timezone

import httpx

from app import db
from app.plan_usage import fetch, reports
from tests.core.plans._support import account, at, event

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


def test_zai_bad_hours_and_short_series_are_not_zero_usage():
    start = datetime(2026, 12, 9, tzinfo=UTC)
    end = start + timedelta(hours=1)
    zero = {"x_time": ["2026-12-09 08:00"], "modelCallCount": [0], "modelDataList": []}
    assert fetch.parse_zai([(start, end, zero)])["totals"] == {"requests": 0, "tokens": 0}
    for bad in ({}, {**zero, "x_time": ["2026-12-09 07:00"]}, {**zero, "modelCallCount": []},
                {**zero, "x_time": zero["x_time"] * 2, "modelCallCount": [0, 0]},
                {**zero, "modelDataList": [{"modelName": "m", "tokensUsage": []}]},
                {**zero, "modelDataList": [{"modelName": "m", "tokensUsage": [-1]}]}):
        assert fetch.parse_zai([(start, end, bad)]) is None


def test_incomplete_closed_day_cannot_replace_a_good_report(fresh_db, monkeypatch):
    uid, cred = account("zai")
    start, end = "2020-12-09T00:00:00Z", "2020-12-10T00:00:00Z"
    old = reports.save(cred, uid, start, end, {"tokens": 20}, [], source="api")

    async def partial(self, url, **kwargs):
        return httpx.Response(200, json={"data": {"x_time": ["2020-12-09 08:00"], "modelCallCount": [0], "modelDataList": []}})

    monkeypatch.setattr(httpx.AsyncClient, "get", partial)
    rid, error = asyncio.run(fetch.fetch(cred, start, end))
    assert rid is None and "incomplete" in error
    assert reports.reports(cred)[0]["id"] == old


def test_nanogpt_requires_real_token_counts_and_complete_buckets():
    zero = {"totals": {"totalTokens": 0}, "byModel": []}
    assert fetch.parse_nanogpt(zero)["totals"]["tokens"] == 0
    for bad in ({}, {**zero, "error": "unavailable"}, {**zero, "totals": {}}, {**zero, "totals": {"totalTokens": True}},
                {"totals": {"totalTokens": 50}, "byModel": [{"model": "m", "totalTokens": 30}]}):
        assert fetch.parse_nanogpt(bad) is None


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


def test_cost_sums_estimated_micros_before_rounding_and_keeps_reported_only_unpriced(fresh_db):
    uid, cred = account()
    event(uid, cred, 1, 25, model="a")
    event(uid, cred, 1, 25, model="b")
    event(uid, cred, 1, 0, model="c", priced=0)
    db.execute("UPDATE usage_events SET reported_cost_micros=500000 WHERE credential_id=? AND model='c'", (cred,))
    got = reports.breakdown(cred, at(0), at(2))
    assert got["totals"]["cost_usd"] == got["daily"][0]["cost_usd"] == 0.0001
    assert got["totals"]["unpriced"] == 1


def test_duplicate_names_sum_on_both_sides_without_inventing_missing_metrics(fresh_db):
    uid, cred = account()
    event(uid, cred, 1, 100, model="vendor/m-mini")
    event(uid, cred, 1, 100, model="vendor/M Mini")
    reports.save(cred, uid, at(0), at(2), {}, [{"model": "M Mini", "tokens": 1200, "requests": 1},
                                              {"model": "m-mini", "tokens": 1000}])
    (row,) = reports.compare(reports.reports(cred)[0], reports.breakdown(cred, at(0), at(2)))["models"]
    assert row["matched"] and row["tokens"]["diff"] == 0
    assert row["requests"]["reported"] is None


def test_ambiguous_bare_names_cannot_steal_qualified_matches(fresh_db):
    uid, cred = account()
    for name in ("a/m", "b/m", "c/n"):
        event(uid, cred, 1, 100, model=name)
    reports.save(cred, uid, at(0), at(2), {}, [{"model": name, "tokens": 1100} for name in ("m", "a/m", "d/n")])
    rows = reports.compare(reports.reports(cred)[0], reports.breakdown(cred, at(0), at(2)))["models"]
    assert {r["model"]: r["matched"] for r in rows} == {"m": False, "a/m": True, "b/m": False, "c/n": False, "d/n": False}
    assert rows[0]["tokens"]["pct"] is None
    assert rows[1]["tokens"]["diff"] == 0


def test_the_daily_job_replaces_a_provisional_report_once_after_close(fresh_db, monkeypatch):
    uid, cred = account("zai")
    today = datetime.now(UTC).date()
    start, end = ((today - timedelta(days=n)).isoformat() + "T00:00:00Z" for n in (1, 0))
    old = reports.save(cred, uid, start, end, {"tokens": 5}, [], source="api")
    db.execute("UPDATE provider_reports SET created_at=? WHERE id=?", (start, old))
    calls = []

    async def fake(row, extra, start, end):
        calls.append(start.date())
        return {"totals": {"tokens": 10}, "models": []}, ""

    monkeypatch.setattr(fetch, "BACKFILL_DAYS", 1)
    monkeypatch.setattr(fetch, "_failed", {})
    monkeypatch.setitem(fetch.ADAPTERS, "zai", fake)
    asyncio.run(fetch.fetch_due())
    asyncio.run(fetch.fetch_due())
    assert calls == [today - timedelta(days=1)]
    (new,) = reports.reports(cred)
    assert new["id"] != old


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
