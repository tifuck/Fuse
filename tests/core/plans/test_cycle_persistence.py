"""Recomputing a meter does not rewrite unchanged measurements or erase history."""
import pytest

from app import db
from app.plan_usage import catalog, cycles, metering
from tests.core.plans._support import account, at, epoch, event, reading

DAY = 24 * 60


def _meters(pct):
    return [{"k": "5h", "span": 18000, "pct": pct, "reset": epoch(300)},
            {"k": "7d", "span": 604800, "pct": pct, "reset": epoch(7 * DAY)}]


def test_only_changed_measurements_get_a_new_computation_time(fresh_db):
    uid, cred = account()
    reading(cred, 0, _meters(0))
    event(uid, cred, 10, 1000)
    reading(cred, 20, _meters(10))
    assert cycles.build(cred) == 2
    db.execute("UPDATE quota_cycles SET computed_at=? WHERE credential_id=?", (at(25), cred))
    old = {r["k"]: r for r in db.fetchall("SELECT * FROM quota_cycles WHERE credential_id=?", (cred,))}

    event(uid, cred, 30, 2000)
    reading(cred, 40, [_meters(20)[1]])
    assert cycles.build(cred, full=True) == 2
    new = {r["k"]: r for r in db.fetchall("SELECT * FROM quota_cycles WHERE credential_id=?", (cred,))}
    assert new["5h"] == old["5h"]
    assert new["7d"]["id"] == old["7d"]["id"]
    assert new["7d"]["computed_at"] != at(25)
    assert new["7d"]["cost_clean"] == 3000


@pytest.mark.parametrize("tier, split, expected", [("max", None, [7000]), ("pro", 15, [1000, 4000])])
def test_concurrent_plan_correction_discards_and_requeues_stale_measurement(fresh_db, monkeypatch, tier, split, expected):
    catalog.ensure_seed()
    uid, cred = account()
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "claude", "pro", at(-10))
    for t in (0, 10, 20, 30):
        reading(cred, t, _meters(t)[:1])
    event(uid, cred, 5, 1000)
    event(uid, cred, 15, 2000, model="claude-fable-5-2")  # included only on Max
    event(uid, cred, 25, 4000)
    assert cycles.build_due() == 1
    plan = db.fetchone("SELECT id FROM sub_plans WHERE provider='claude' AND tier=?", (tier,))["id"]
    measure = metering.measure

    def correct(*args):
        stale = measure(*args)
        monkeypatch.setattr(metering, "measure", measure)
        catalog.set_account(cred, plan_id=plan, price_micros=None, period_months=None, fuse_only=False,
                            changed_at=at(split) if split else None)
        return stale

    monkeypatch.setattr(metering, "measure", correct)
    assert cycles.build(cred) is None
    rows = db.fetchall("SELECT plan_id, cost_clean FROM quota_cycles WHERE credential_id=? ORDER BY start_at", (cred,))
    assert [(r["plan_id"], r["cost_clean"]) for r in rows] == [(plan, cost) for cost in expected]
    assert cycles.build_due() == 1
    assert cycles.build_due() == 0


def test_a_meter_no_longer_forming_a_cycle_is_removed(fresh_db):
    _, cred = account()
    reading(cred, 0, _meters(0))
    reading(cred, 10, _meters(10))
    assert cycles.build(cred) == 2
    db.execute("DELETE FROM quota_readings WHERE credential_id=? AND taken_at=?", (cred, at(10)))
    assert cycles.build(cred) == 0
    assert not db.fetchone("SELECT id FROM quota_cycles WHERE credential_id=?", (cred,))


@pytest.mark.parametrize("drift", [0, 120])
def test_full_rebuild_does_not_replace_a_saved_week_with_its_retained_tail(fresh_db, monkeypatch, drift):
    uid, cred = account()
    now = epoch(8 * DAY)
    monkeypatch.setattr(cycles.time, "time", lambda: now)
    week = _meters(0)[1]
    reading(cred, 0, [week])
    event(uid, cred, 30, 1000)
    reading(cred, 2 * DAY, [{**week, "pct": 10, "reset": week["reset"] + drift}])
    event(uid, cred, 3 * DAY, 2000)
    reading(cred, 4 * DAY, [{**week, "pct": 30, "reset": week["reset"] + drift}])
    assert cycles.build(cred, full=True) == 1
    sql = "SELECT * FROM quota_cycles WHERE credential_id=?"
    (saved,) = db.fetchall(sql, (cred,))
    assert (saved["pct_clean"], saved["cost_clean"]) == (30, 3000)

    now = epoch(181 * DAY)
    db.execute("DELETE FROM quota_readings WHERE credential_id=? AND taken_at<?", (cred, at(DAY)))
    cycles.build(cred, full=True)
    assert db.fetchall(sql, (cred,)) == [saved]


@pytest.mark.parametrize("drift", [-120, 120, 121])
def test_before_the_rebuild_cutoff_only_a_matching_reset_is_replaced(fresh_db, drift):
    _, cred = account()
    reset = epoch(DAY)
    for days, pct in [(-6, 10), (-4, 20)]:
        reading(cred, days * DAY, [{"k": "7d", "span": 604800, "pct": pct, "reset": reset}])
    assert cycles.build(cred, full=True) == 1
    db.execute("UPDATE quota_cycles SET reset_at=? WHERE credential_id=?", (reset + drift, cred))
    assert cycles.build(cred) == 1
    stored = db.fetchall("SELECT reset_at FROM quota_cycles WHERE credential_id=?", (cred,))
    assert {r["reset_at"] for r in stored} == ({reset} if abs(drift) <= 120 else {reset, reset + drift})
