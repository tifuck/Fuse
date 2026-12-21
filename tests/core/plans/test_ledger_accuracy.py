"""Subscription actuals and provider reconciliation count different traffic."""

import pytest

from app import db
from app.plan_usage import catalog, ledger, reports
from ._support import account, at, epoch, event, reading


@pytest.mark.parametrize("tier", ["pro", "team"])
def test_extra_spend_follows_historical_tier_not_todays_plan(fresh_db, tier):
    catalog.ensure_seed()
    uid, cred = account()
    db.execute("UPDATE sub_plans SET aliases=? WHERE provider='claude' AND tier=?", ('["old-seat"]', tier))
    db.execute("INSERT INTO credential_plans(credential_id, detected, started_at, ended_at) VALUES(?,?,?,?)",
               (cred, "old-seat", at(0), at(20)))
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "claude", "max", at(20))
    event(uid, cred, 1, 7_000_000, model="claude/claude-fable-5-2")
    event(uid, cred, 2, 0, model="Fable", priced=0)
    event(uid, cred, 3, 1_000_000, model="opus")
    event(uid, cred, 20, 3_000_000, model="claude/claude-fable-5-2")
    event(uid, cred, 21, 0, model="unknown", priced=0)
    event(uid, cred, 22, 9_000_000)
    start, end = at(0), at(22)
    summary = ledger.summarize([cred], start, end)[cred]
    assert (summary["cost"], summary["first"], summary["unpriced"]) == (4_000_000, at(3), 1)
    assert (summary["current_start"], summary["current_first"], summary["current_cost"]) == (at(20), at(20), 3_000_000)
    plan = reports.breakdown(cred, start, end, plan_only=True)
    assert (plan["totals"]["cost_usd"], plan["totals"]["unpriced"], plan["totals"]["requests"]) == (4, 1, 3)
    assert sum(d["cost_usd"] for d in plan["daily"]) == sum(h[1] for h in ledger.hourly(cred, start, end)) == 4
    assert sum(h[2] for h in ledger.hourly(cred, start, end)) == plan["totals"]["tokens"] == 3300
    all_traffic = reports.breakdown(cred, start, end)["totals"]
    assert (all_traffic["cost_usd"], all_traffic["unpriced"], all_traffic["requests"]) == (11, 2, 5)


def test_first_observation_is_not_a_change_or_an_exposure_start(fresh_db):
    catalog.ensure_seed()
    uid, cred = account()
    _, idle = account()
    event(uid, cred, 0, 1_000_000)
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "claude", "pro", at(10))
    summaries = ledger.summarize([cred, idle], at(0), at(60))
    assert summaries[idle]["first"] is None and summaries[idle]["cost"] == 0
    first = summaries[cred]
    assert (first["current_start"], first["current_first"], first["current_cost"]) == (None, at(0), 1_000_000)
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "claude", "max", at(20))
    changed = ledger.summarize([cred], at(0), at(60))[cred]
    assert changed["uncertain"] and changed["cost"] == 1_000_000
    assert (changed["current_start"], changed["current_first"], changed["current_cost"]) == (at(20), None, 0)


def test_cap_with_flat_week_excludes_likely_overage_but_keeps_weekly_spill(fresh_db):
    uid, cred = account()
    for t, pct in [(0, 10), (10, 10), (20, 12)]:
        reading(cred, t, [{"k": "5h", "reset": epoch(300), "pct": 100},
                          {"k": "7d", "reset": epoch(7 * 1440), "pct": pct}])
    event(uid, cred, 5, 8_000_000)
    event(uid, cred, 15, 2_000_000)
    event(uid, cred, 300, 1_000_000)
    start, end = at(1), at(301)
    summary = ledger.summarize([cred], start, end)[cred]
    assert summary["uncertain"] and summary["cost"] == 3_000_000 and summary["first"] == at(15)
    assert sum(h[1] for h in ledger.hourly(cred, start, end)) == 3
    assert reports.breakdown(cred, start, end, plan_only=True)["totals"]["requests"] == 2
    assert reports.breakdown(cred, start, end)["totals"]["cost_usd"] == 11


def test_known_go_lane_beats_cap_inference_and_retry_is_not_a_second_request(fresh_db):
    uid, cred = account("opencode_go")
    db.save_model_price("opencode_go", "m", 2_000_000, None, 0, None, origin="auto")
    for t in (0, 10):
        reading(cred, t, [{"k": "5h", "reset": epoch(300), "pct": 100}])
    for t, lane in enumerate(("subscription", "subscription", "paid"), 1):
        db.record_usage(uid, None, cred, "m", {"billing_lane": lane, "prompt_tokens": 1000, "cost_micros": 1000},
                        at(t), provider="opencode_go", count_request=t != 1)
    start, end = at(0), at(10)
    summary = ledger.summarize([cred], start, end)[cred]
    assert summary["cost"] == 2000 and not summary["uncertain"]
    plan = reports.breakdown(cred, start, end, plan_only=True)["totals"]
    assert (plan["requests"], plan["tokens"], plan["cost_usd"]) == (1, 2000, 0.002)
    assert reports.breakdown(cred, start, end)["totals"]["tokens"] == 3000
    db.save_model_price("opencode_go", "m", 3_000_000, None, 0, None)
    assert ledger.summarize([cred], start, end)[cred]["cost"] == 6000
