"""Cycles turn readings and Fuse usage into the value of 100% of a window."""

import pytest

from app import db
from app.plan_usage import cycles, views
from tests.core.plans._support import account, epoch, event, reading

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
    assert cycle["pct_total"] == 10.0 and cycle["cost_total"] == 1_000_000


def test_a_rolling_window_counts_one_span_from_a_cold_start(fresh_db):
    uid, cred = account("zai")
    five = lambda pct, reset_minutes: [{"k": "5h", "span": 5 * 3600, "pct": pct, "reset": epoch(reset_minutes)}]
    reading(cred, 0, five(0.0, 300), invokes=0)
    event(uid, cred, 30, 2_000_000)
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
