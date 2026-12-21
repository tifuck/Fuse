"""Only the matching window, tier and billing lane can explain a rise."""
import json

import pytest

from app import db
from app.plan_usage import catalog, cycles, reports, views
from tests.core.plans._support import account, at, epoch, event, reading


def _window(pct, k="5h", reset=300):
    return {"k": k, "span": 18000, "pct": pct, "reset": epoch(reset)}


@pytest.mark.parametrize("new_plan,pct,kind", [("pro", 0, "reset"), ("pro", 5, "reset"), ("max", 20, "plan")])
def test_a_rolling_meter_never_values_usage_across_an_early_reset_or_upgrade(fresh_db, new_plan, pct, kind):
    uid, cred = account("zai")
    rolling = lambda t, pct: [_window(pct, reset=t + 300)]
    reading(cred, 0, rolling(0, 0))
    event(uid, cred, 10, 1000)
    reading(cred, 15, rolling(15, 20))
    reading(cred, 20, rolling(20, 20))
    event(uid, cred, 30, 9000)  # straddles the reset
    reading(cred, 40, rolling(40, pct), new_plan)
    event(uid, cred, 50, 2000)
    reading(cred, 60, rolling(60, pct + 10), new_plan)
    event(uid, cred, 310, 3000)
    reading(cred, 320, rolling(320, pct + 20), new_plan)
    cycles.build(cred)
    rows = db.fetchall("SELECT * FROM quota_cycles WHERE credential_id=? ORDER BY start_at", (cred,))
    # Only a cold start earns another full span.
    assert [(r["start_kind"], r["pct_clean"], r["cost_clean"]) for r in rows] == [
        ("window", 20, 1000), (kind, 10, 2000) if pct else (kind, 20, 5000)]


def test_activity_in_another_group_cannot_explain_a_gemini_rise(fresh_db):
    uid, cred = account("antigravity")
    for t, pct, invokes in [(0, 0, 0), (20, 10, 1), (40, 30, 2)]:
        reading(cred, t, [_window(pct, "gemini:5h")], invokes=invokes)
    db.execute("UPDATE quota_readings SET busy=1 WHERE credential_id=? AND taken_at=?", (cred, at(40)))
    event(uid, cred, 10, 1000, model="gemini-4")
    event(uid, cred, 30, 4000, model="claude-5")
    cycles.build(cred)
    (row,) = db.fetchall("SELECT * FROM quota_cycles WHERE credential_id=?", (cred,))
    assert (row["offsite_pct"], row["pct_clean"], row["cost_clean"]) == (20, 10, 1000)


def test_tier_correction_during_measurement_survives_cycle_replacement(fresh_db, monkeypatch):
    uid, cred = account()
    catalog.ensure_seed()
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "claude", "pro", at(0))
    reading(cred, 0, [_window(0)])
    event(uid, cred, 10, 1000)
    reading(cred, 20, [_window(10)])
    cycles.build(cred)
    tier = db.fetchone("SELECT id FROM sub_plans WHERE provider='claude' AND tier='max'")["id"]
    measure = cycles._measure

    def correct(*args):
        result = measure(*args)
        catalog.set_account(cred, plan_id=tier, price_micros=None, period_months=None, fuse_only=False)
        return result

    monkeypatch.setattr(cycles, "_measure", correct)
    cycles.build(cred, full=True)
    assert db.fetchone("SELECT plan_id FROM quota_cycles WHERE credential_id=?", (cred,))["plan_id"] == tier


def test_a_stalled_reprice_defers_only_the_affected_account(fresh_db, monkeypatch):
    monkeypatch.setattr(cycles, "_last_id", 0)
    creds = []
    for model in ("a", "b"):
        uid, cred = account()
        creds.append(cred)
        reading(cred, 0, [_window(0)])
        event(uid, cred, 10, 1000, model=model)
        reading(cred, 20, [_window(10)])
    marker = db._reprice_marker("claude", "a")
    db.execute("INSERT INTO schema_meta(key, value) VALUES(?, ?)", (marker, json.dumps(["claude", "a"])))
    try:
        cycles.build_due()
        assert [r["credential_id"] for r in db.fetchall("SELECT credential_id FROM quota_cycles")] == creds[1:]
    finally:
        db.execute("DELETE FROM schema_meta WHERE key=?", (marker,))


def test_a_nanogpt_charge_is_account_traffic_but_not_subscription_value(fresh_db):
    uid, cred = account("nanogpt")
    reading(cred, 0, [_window(0)])
    db.save_model_price("nanogpt", "model", 1_000_000, None, 0, None)
    for t, lane, cost in [(1, "subscription", None), (2, "paid", None), (3, "subscription", 100)]:
        db.record_usage(uid, None, cred, "model", {"billing_lane": lane, "cost_micros": cost, "prompt_tokens": 1000},
                        at(t), provider="nanogpt")
    reading(cred, 4, [_window(10)])
    cycles.build(cred)
    assert views.page(uid, False)["accounts"][0]["month"]["realized_usd"] == 0.001
    detail = views.account(uid, False, cred, at(0), at(5))
    assert detail["cycles"][0]["events"] == 1
    assert sum(row[2] for row in detail["hourly"]) == detail["usage"]["totals"]["tokens"] == 1000
    assert reports.breakdown(cred, at(0), at(5))["totals"]["tokens"] == 3000


def test_a_backdated_report_is_visible_even_after_sixty_daily_reports(fresh_db):
    uid, cred = account("nanogpt")
    with db.tx() as conn:
        conn.executemany("INSERT INTO provider_reports(credential_id, period_start, period_end, created_at, source) "
                         "VALUES (?, ?, ?, ?, 'api')", [(cred, at(i), at(i + 1440), db.now()) for i in range(0, 60 * 1440, 1440)])
    rid = reports.save(cred, uid, at(-1440), at(0), {"requests": 1}, [])
    saved = reports.reports(cred)
    assert len(saved) == 60 and saved[0]["id"] == rid
