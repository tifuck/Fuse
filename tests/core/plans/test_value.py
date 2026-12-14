"""Valuation needs a matching meter, plan, period and workload."""

import pytest
from fastapi import HTTPException

from app import db, pricing
from app.plan_usage import catalog, cycles, views
from app.web import plans
from tests.core.plans._support import account, at, epoch, event, reading


DAY = 86400


def _window(pct, days=7, key="plan"):
    return {"k": key, "span": days * DAY, "pct": pct, "reset": epoch(days * 1440)}


def test_model_meter_does_not_claim_the_whole_account(fresh_db):
    uid, cred = account()
    keys = ["7d", "m:seven_day_fable", "m:unidentified"]
    reading(cred, 0, [_window(0, key=k) for k in keys])
    event(uid, cred, 2, 2_000_000, model="claude/claude-fable-5-2")
    event(uid, cred, 5, 8_000_000, model="claude-opus-5-5")
    reading(cred, 10, [_window(20, key=k) for k in keys])
    cycles.build(cred)
    (acct,) = views.page(uid, False)["accounts"]
    caps = {win["k"]: win["capacity"] for win in acct["windows"]}
    assert caps["7d"]["usd"] == 50
    assert caps["m:seven_day_fable"]["usd"] == 10
    assert caps["m:seven_day_fable"]["tokens"]["input"] == 5000
    assert caps["m:unidentified"] is None


def test_plan_span_is_local_and_calendar_periods_scale_individually(fresh_db):
    catalog.ensure_seed()
    for provider, name, days in [("claude", "pro", 7), ("chatgpt", "pro", 30)]:
        uid, cred = account(provider)
        with db.tx() as conn:
            catalog.note_plan(conn, cred, provider, name, at(0))
        reading(cred, 0, [_window(0, days)])
        event(uid, cred, 1, days * 100_000)
        reading(cred, 10, [_window(10, days)])
        cycles.build(cred)
    page = views.page(uid, True)
    assert [a["month"]["possible_usd"] for a in page["accounts"]] == [30.44, 30.44]
    assert [t["possible_usd"] for t in page["tiers"]] == [30.44, 30.44]


def test_retry_cost_counts_but_not_as_a_second_request(fresh_db):
    uid, cred = account()
    reading(cred, 0, [_window(0)])
    event(uid, cred, 5, 500_000)
    db.execute("UPDATE usage_events SET count_request=0 WHERE credential_id=?", (cred,))
    event(uid, cred, 10, 1_000_000)
    reading(cred, 15, [_window(10)])
    cycles.build(cred)
    (c,) = views.account(uid, False, cred, at(0), at(20))["cycles"]
    assert c["events"] == 1 and c["capacity_usd"] == 15


def test_shorter_bottleneck_caps_value_and_its_token_count():
    limits = {"1d": {"usd": 2, "tokens": {"input": 100}}, "7d": {"usd": 28, "tokens": {"input": 3500}}}
    assert views._possible(limits, {"1d": DAY, "7d": DAY * 7}) == (60_880_000, {"input": 3044})


def test_low_estimates_require_two_substantial_clean_cycles(fresh_db):
    uid, cred = account()
    for start, pct, cost in [(-2880, 25, 200_000), (-1440, 20, 400_000), (0, 6, 20_000)]:
        w = {"k": "1d", "span": DAY, "reset": epoch(start + 1440)}
        reading(cred, start, [{**w, "pct": 0}])
        event(uid, cred, start + 1, cost, prompt=100 if pct == 6 else 1000)
        reading(cred, start + 10, [{**w, "pct": pct}])
    cycles.build(cred)
    rows = db.fetchall("SELECT * FROM quota_cycles WHERE credential_id=? ORDER BY start_at", (cred,))
    assert views.capacity(rows[:1])["min_tokens"] is None
    assert views.capacity(rows)["min_tokens"] == 4400


def test_tiny_cycle_is_not_extrapolated_in_details(fresh_db):
    uid, cred = account()
    reading(cred, 0, [_window(0)])
    event(uid, cred, 5, 1_000_000)
    reading(cred, 10, [_window(0.1)])
    cycles.build(cred)
    (c,) = views.account(uid, False, cred, at(0), at(20))["cycles"]
    assert c["capacity_usd"] is None


@pytest.mark.parametrize("bad", ["nan", "1e400"])
def test_admin_limits_must_be_finite(bad):
    with pytest.raises(HTTPException):
        plans._published(f"7d={bad}")


def test_borrowed_fast_charges_the_served_model_not_the_requested_one(fresh_db):
    owner, cred = account("chatgpt")
    other, _ = account("chatgpt")
    for model, rate in [("test", 1), ("test-fast", 2)]:
        db.save_model_price("chatgpt", model, rate * 1_000_000, None, 4_000_000, None)
    for uid in (owner, other):
        db.record_usage(uid, None, cred, "test-fast", {"prompt_tokens": 1000}, provider="chatgpt")
    rows = db.fetchall("SELECT model, requested_model, estimated_cost_micros FROM usage_events WHERE credential_id=? ORDER BY id", (cred,))
    assert [(r["model"], r["requested_model"], r["estimated_cost_micros"]) for r in rows] == [
        ("test-fast", "test-fast", 2000), ("test", "test-fast", 1000)]


def test_subscription_usage_normalizes_cached_input_and_does_not_double_count_thoughts(fresh_db):
    uid, cred = account("antigravity")
    db.record_usage(uid, None, cred, "gemini", {"prompt_tokens": 1000, "completion_tokens": 150,
                    "prompt_tokens_details": {"cached_tokens": 500}, "completion_tokens_details": {"reasoning_tokens": 40}},
                    provider="antigravity")
    row = db.fetchone("SELECT * FROM usage_events WHERE credential_id=?", (cred,))
    assert (row["cached_tokens"], row["output_tokens"], row["reasoning_tokens"], row["total_tokens"]) == (500, 150, 40, 1150)


def test_reported_cost_alone_is_not_api_value_and_repricing_rebuilds_cycles(fresh_db, monkeypatch):
    uid, cred = account("devin")
    monkeypatch.setattr(pricing, "_listed_pool_models", set)
    monkeypatch.setattr(cycles, "_last_id", 0)
    reading(cred, 0, [_window(0)])
    db.record_usage(uid, None, cred, "gpt-5-6-sol-low", {"prompt_tokens": 1000, "cost_micros": 500, "usage_status": "complete"},
                    at=at(1), provider="devin")
    reading(cred, 10, [_window(10)])
    cycles.build_due()
    (acct,) = views.page(uid, False)["accounts"]
    assert acct["month"]["unpriced"] == 1 and acct["month"]["possible_usd"] is None
    db.save_model_price("chatgpt", "gpt-5.6-sol", 4_000_000, 400_000, 20_000_000, None)
    assert pricing.auto_price() == ["devin/gpt-5-6-sol-low"]
    cycles.build_due()
    assert db.fetchone("SELECT cost_clean FROM quota_cycles WHERE credential_id=?", (cred,))["cost_clean"] == 4000
    db.delete_model_price("devin", "gpt-5-6-sol-low")
    cycles.build_due()
    assert db.fetchone("SELECT clean FROM quota_cycles WHERE credential_id=?", (cred,))["clean"] == 0
