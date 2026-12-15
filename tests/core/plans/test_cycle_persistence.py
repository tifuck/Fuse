"""Recomputing a meter does not rewrite unchanged measurements or erase history."""
import pytest

from app import db
from app.plan_usage import cycles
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


def test_a_meter_no_longer_forming_a_cycle_is_removed(fresh_db):
    _, cred = account()
    reading(cred, 0, _meters(0))
    reading(cred, 10, _meters(10))
    assert cycles.build(cred) == 2
    db.execute("DELETE FROM quota_readings WHERE credential_id=? AND taken_at=?", (cred, at(10)))
    assert cycles.build(cred) == 0
    assert not db.fetchone("SELECT id FROM quota_cycles WHERE credential_id=?", (cred,))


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
