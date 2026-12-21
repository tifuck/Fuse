"""Cycles turn readings and Fuse usage into the value of 100% of a window."""

import pytest

from app import db
from app.plan_usage import catalog, cycles, views
from tests.core.plans._support import account, at, epoch, event, reading

H = 60


def _week(pct, reset_minutes=7 * 24 * 60):
    return [{"k": "7d", "span": 7 * 86400, "pct": pct, "reset": epoch(reset_minutes)}]


def _cycles(cred):
    return db.fetchall("SELECT * FROM quota_cycles WHERE credential_id=? ORDER BY start_at", (cred,))


def test_a_fixed_window_starts_at_zero_and_prices_one_percent(fresh_db):
    uid, cred = account()
    reading(cred, -1 * H, _week(90.0, reset_minutes=0), invokes=0)
    reading(cred, 1 * H, _week(10.0), invokes=1)
    event(uid, cred, 2 * H, 3_000_000)
    reading(cred, 3 * H, _week(25.0), invokes=2)
    event(uid, cred, 0.5 * H, 1_000_000)
    cycles.build(cred)
    cycle = _cycles(cred)[-1]
    assert cycle["clean"] == 1 and cycle["pct_clean"] == 25.0 and cycle["cost_clean"] == 4_000_000
    assert cycle["start_kind"] == "window" and cycle["reset_pct"] is None
    assert views.capacity([cycle])["usd"] == 16.0


def test_a_rise_without_fuse_traffic_is_left_out_and_the_rest_counts(fresh_db):
    uid, cred = account()
    reading(cred, -1 * H, _week(0.0, reset_minutes=0), invokes=0)
    reading(cred, 1 * H, _week(10.0), invokes=1)
    event(uid, cred, 0.5 * H, 1_000_000)
    reading(cred, 3 * H, _week(30.0), invokes=1)
    cycles.build(cred)
    cycle = _cycles(cred)[-1]
    assert cycle["clean"] == 1 and cycle["offsite_pct"] == 20.0 and cycle["pct_total"] == 30.0
    assert cycle["pct_clean"] == 10.0 and views.capacity([cycle])["usd"] == 10.0


def test_requests_without_token_counts_keep_a_cycle_out(fresh_db):
    uid, cred = account()
    reading(cred, 0.1 * H, _week(0.0), invokes=0)
    event(uid, cred, 0.5 * H, 1_000_000)
    event(uid, cred, 0.6 * H, 0, metered=False)
    reading(cred, 1 * H, _week(10.0), invokes=2)
    cycles.build(cred)
    (cycle,) = _cycles(cred)
    assert cycle["unmetered"] == 1 and cycle["clean"] == 0


def test_a_finer_name_for_the_same_plan_keeps_a_cycle_clean(fresh_db):
    uid, cred = account()
    reading(cred, 0.1 * H, _week(0.0), plan="max")
    event(uid, cred, 0.5 * H, 1_000_000)
    reading(cred, 1 * H, _week(10.0), plan="max_5x", invokes=1)
    cycles.build(cred)
    (cycle,) = _cycles(cred)
    assert cycle["clean"] == 1 and cycle["pct_clean"] == 10.0


def test_the_first_cycle_watched_starts_at_its_first_reading_not_at_zero(fresh_db):
    uid, cred = account()
    event(uid, cred, 0.5 * H, 1_000_000)
    reading(cred, 1 * H, _week(60.0), invokes=1)
    event(uid, cred, 2 * H, 2_000_000)
    reading(cred, 3 * H, _week(70.0), invokes=2)
    cycles.build(cred)
    (cycle,) = _cycles(cred)
    assert cycle["pct_clean"] == 10.0 and cycle["cost_clean"] == 2_000_000


@pytest.mark.parametrize("drift", [0, 1])
def test_a_first_cycle_older_than_the_rebuild_range_is_replaced_not_duplicated(fresh_db, drift):
    uid, cred = account()
    day = 24 * H
    reading(cred, -9 * day, _week(10.0, reset_minutes=-3 * day))
    reading(cred, -7 * day, _week(20.0, reset_minutes=-3 * day), invokes=1)
    event(uid, cred, -4.5 * day, 1_000_000)
    reading(cred, -4 * day, _week(30.0, reset_minutes=-3 * day + drift), invokes=2)
    event(uid, cred, -3.7 * day, 1_000_000)
    reading(cred, -3.5 * day, _week(40.0, reset_minutes=-3 * day + drift), invokes=3)
    cycles.build(cred, full=True)
    cycles.build(cred)
    (cycle,) = _cycles(cred)
    assert cycle["pct_total"] == 30.0 and cycle["cost_total"] == 2_000_000


def test_a_rolling_window_counts_one_span_from_a_cold_start(fresh_db):
    # Rolling is what the reset time does (it moves while in use), not who the provider is.
    uid, cred = account("zai")
    five = lambda pct, reset_minutes: [{"k": "5h", "span": 5 * 3600, "pct": pct, "reset": epoch(reset_minutes)}]
    reading(cred, 0, five(0.0, 300), invokes=0)
    event(uid, cred, 30, 2_000_000)
    reading(cred, 40, five(20.0, 310), invokes=1)
    reading(cred, 60, five(20.0, 330), invokes=1)
    event(uid, cred, 290, 1_000_000)
    reading(cred, 299, five(30.0, 360), invokes=2)
    event(uid, cred, 320, 5_000_000)
    reading(cred, 330, five(35.0, 400), invokes=3)
    cycles.build(cred)
    (cycle,) = _cycles(cred)
    assert cycle["rolling"] == 1 and cycle["pct_clean"] == 30.0 and cycle["cost_clean"] == 3_000_000


def test_usage_after_a_window_is_full_is_left_out(fresh_db):
    uid, cred = account()
    reading(cred, -1 * H, _week(0.0, reset_minutes=0), invokes=0)
    event(uid, cred, 0.5 * H, 5_000_000)
    reading(cred, 1 * H, _week(100.0), invokes=1)
    event(uid, cred, 2 * H, 9_000_000)
    reading(cred, 3 * H, _week(100.0), invokes=2)
    cycles.build(cred)
    cycle = _cycles(cred)[-1]
    assert cycle["pct_clean"] == 100.0 and cycle["cost_clean"] == 5_000_000


def test_use_that_falls_before_its_reset_starts_a_new_cycle_and_both_count(fresh_db):
    uid, cred = account()
    reading(cred, -1 * H, _week(90.0, reset_minutes=0), invokes=0)
    event(uid, cred, 0.5 * H, 1_000_000)
    reading(cred, 1 * H, _week(10.0), invokes=1)
    event(uid, cred, 2 * H, 2_000_000)
    reading(cred, 3 * H, _week(30.0), invokes=2)
    event(uid, cred, 3.5 * H, 5_000_000)
    reading(cred, 4 * H, _week(0.0), invokes=3)
    event(uid, cred, 5 * H, 4_000_000)
    reading(cred, 6 * H, _week(20.0), invokes=4)
    cycles.build(cred)
    before, after = _cycles(cred)[-2:]
    assert (before["start_kind"], before["clean"], before["pct_clean"], before["cost_clean"]) == ("window", 1, 30.0, 3_000_000)
    assert (after["start_kind"], after["clean"], after["pct_clean"], after["cost_clean"]) == ("reset", 1, 20.0, 4_000_000)
    assert before["closed"] == 1 and after["reset_pct"] == 30.0


@pytest.mark.parametrize("provider", ["chatgpt", "zai"])
def test_a_partial_reset_with_the_same_deadline_only_returns_the_drop(fresh_db, provider):
    _, cred = account(provider)
    for t, pct in [(0, 0), (10, 60), (20, 25), (30, 40)]:
        reading(cred, t, [{"k": "5h", "span": 18000, "pct": pct, "reset": epoch(300)}])
    cycles.build(cred)
    before, after = _cycles(cred)
    assert (before["pct_total"], after["pct_total"], after["reset_pct"]) == (60, 15, 35)


@pytest.mark.parametrize("after_pct", [10.0, 70.0])
def test_a_reset_that_starts_a_full_window_early_is_an_early_reset_from_zero(fresh_db, after_pct):
    # ChatGPT's granted reset moves the weekly reset a full span on from the
    # moment it happens; use can pass the old percent before the next read.
    uid, cred = account("chatgpt")
    reading(cred, 0.1 * H, _week(0.0))
    event(uid, cred, 0.5 * H, 3_000_000)
    reading(cred, 1 * H, _week(60.0), invokes=1)
    event(uid, cred, 1.5 * H, 9_000_000)
    event(uid, cred, 2.5 * H, 1_000_000)
    reading(cred, 3 * H, _week(after_pct, reset_minutes=2 * H + 7 * 24 * 60), invokes=3)
    cycles.build(cred)
    before, after = _cycles(cred)
    assert (before["start_kind"], before["closed"], before["pct_clean"], before["cost_clean"]) == ("window", 1, 60.0, 3_000_000)
    assert (after["start_kind"], after["reset_pct"], after["start_at"]) == ("reset", 60.0, at(2 * H))
    assert (after["clean"], after["pct_clean"], after["cost_clean"]) == (1, after_pct, 1_000_000)


def test_an_upgrade_in_the_same_window_splits_the_cycle_by_plan(fresh_db):
    uid, cred = account("chatgpt")
    reading(cred, 0.1 * H, _week(0.0), plan="pro")
    event(uid, cred, 0.5 * H, 1_000_000)
    reading(cred, 1 * H, _week(20.0), plan="pro", invokes=1)
    reading(cred, 2 * H, _week(20.0), plan="promax", invokes=1)
    event(uid, cred, 2.5 * H, 1_000_000)
    reading(cred, 3 * H, _week(25.0), plan="promax", invokes=2)
    cycles.build(cred)
    got = [(c["plan"], c["start_kind"], c["clean"], c["pct_clean"]) for c in _cycles(cred)]
    assert got == [("pro", "window", 1, 20.0), ("promax", "plan", 1, 5.0)]


def test_a_dated_plan_change_splits_a_cycle_whose_readings_name_no_plan(fresh_db):
    catalog.ensure_seed()
    tier = {r["tier"]: r["id"] for r in db.fetchall("SELECT id, tier FROM sub_plans WHERE provider='claude'")}
    uid, cred = account()
    db.execute("INSERT INTO credential_plans (credential_id, plan_id, detected, started_at) VALUES (?,?,?,?)",
               (cred, tier["pro"], "", at(-2 * H)))
    reading(cred, 0.1 * H, _week(0.0), plan="")
    event(uid, cred, 0.5 * H, 1_000_000)
    reading(cred, 1 * H, _week(20.0), plan="", invokes=1)
    reading(cred, 2 * H, _week(20.0), plan="", invokes=1)
    event(uid, cred, 2.5 * H, 1_000_000)
    reading(cred, 3 * H, _week(25.0), plan="", invokes=2)
    with pytest.raises(ValueError):
        catalog.set_account(cred, plan_id=tier["max"], price_micros=None, period_months=None, fuse_only=False,
                            changed_at=at(-3 * H))
    catalog.set_account(cred, plan_id=tier["max"], price_micros=None, period_months=None, fuse_only=False,
                        changed_at=at(1.5 * H))
    cycles.build(cred)
    got = [(c["plan_id"], c["start_kind"], c["clean"], c["pct_clean"]) for c in _cycles(cred)]
    assert got == [(tier["pro"], "window", 1, 20.0), (tier["max"], "plan", 1, 5.0)]


def test_a_new_fixed_window_cannot_start_at_zero_in_the_previous_plan(fresh_db):
    uid, cred = account()
    catalog.ensure_seed()
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "claude", "pro", at(-2 * H))
        catalog.note_plan(conn, cred, "claude", "max", at(H))
    reading(cred, -H, _week(80, reset_minutes=0))
    event(uid, cred, 0.5 * H, 9000)  # after the window opened, but still on Pro
    reading(cred, H, _week(20), plan="max")
    event(uid, cred, 1.5 * H, 1000)
    reading(cred, 2 * H, _week(25), plan="max")
    cycles.build(cred, full=True)
    (cycle,) = _cycles(cred)
    assert (cycle["start_at"], cycle["pct_clean"], cycle["cost_clean"]) == (at(H), 5, 1000)


@pytest.mark.parametrize("name", ["max", "pro"])
def test_a_rolling_period_change_keeps_the_original_cold_start_deadline(fresh_db, name):
    uid, cred = account("zai")
    catalog.ensure_seed()
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "zai", "pro", at(-H))
    tier = db.fetchone("SELECT id FROM sub_plans WHERE provider='zai' AND tier='max'")["id"]
    catalog.set_account(cred, plan_id=tier, price_micros=None, period_months=None, fuse_only=False, changed_at=at(30))
    for t, pct in [(0, 0), (20, 20), (40, 25), (60, 35), (320, 45)]:
        reading(cred, t, [{"k": "5h", "span": 18000, "pct": pct, "reset": epoch(t + 300)}],
                plan="pro" if t < 30 else name)
    for t, cost in [(10, 1000), (30, 9000), (50, 2000), (310, 3000)]:
        event(uid, cred, t, cost)
    cycles.build(cred)
    before, after = _cycles(cred)
    assert (before["pct_clean"], before["cost_clean"]) == (20, 1000)
    assert (after["plan_id"], after["start_kind"], after["pct_clean"], after["cost_clean"]) == (tier, "plan", 10, 2000)


def test_a_rebuild_that_starts_between_a_reset_and_its_window_keeps_both_cycles(fresh_db):
    uid, cred = account()
    day = 24 * H
    week = lambda pct: _week(pct, reset_minutes=-0.5 * day)
    reading(cred, -6.5 * day, week(10.0))
    event(uid, cred, -6.2 * day, 1_000_000)
    reading(cred, -6 * day, week(20.0), invokes=1)
    reading(cred, -5.5 * day, week(0.0), invokes=1)
    event(uid, cred, -5 * day, 2_000_000)
    reading(cred, -4.5 * day, week(10.0), invokes=2)
    cycles.build(cred, full=True)
    full = [(c["start_kind"], c["reset_at"], c["pct_total"], c["cost_total"]) for c in _cycles(cred)]
    cycles.build(cred)
    assert [(c["start_kind"], c["reset_at"], c["pct_total"], c["cost_total"]) for c in _cycles(cred)] == full
    assert [k for k, *_ in full] == ["window", "reset"]


def test_a_small_fall_is_noise_and_the_cycle_stays_whole_and_clean(fresh_db):
    uid, cred = account("antigravity")
    reading(cred, 0.1 * H, _week(0.0))
    event(uid, cred, 0.5 * H, 1_000_000)
    reading(cred, 1 * H, _week(20.0), invokes=1)
    reading(cred, 1.5 * H, _week(18.3), invokes=1)
    event(uid, cred, 2 * H, 1_000_000)
    reading(cred, 3 * H, _week(30.0), invokes=2)
    cycles.build(cred)
    (cycle,) = _cycles(cred)
    assert cycle["clean"] == 1 and cycle["pct_clean"] == 30.0 and cycle["cost_clean"] == 2_000_000


def test_each_antigravity_group_counts_only_its_own_models(fresh_db):
    uid, cred = account("antigravity")
    both = lambda gemini, partner: [{**_week(gemini)[0], "k": "gemini:7d"}, {**_week(partner)[0], "k": "claude_gpt:7d"}]
    reading(cred, 0.1 * H, both(0.0, 0.0))
    event(uid, cred, 0.5 * H, 1_000_000, model="gemini-4-neon")
    event(uid, cred, 0.6 * H, 4_000_000, model="claude-opus-5-5")
    reading(cred, 1 * H, both(10.0, 20.0), invokes=2)
    cycles.build(cred)
    cost = {c["k"]: c["cost_clean"] for c in _cycles(cred)}
    assert cost == {"gemini:7d": 1_000_000, "claude_gpt:7d": 4_000_000}
