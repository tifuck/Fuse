"""Only sustained, comparable work can move the account's capacity log."""

import json

import pytest

from app import db
from app.plan_usage import catalog, changes, cycles, views
from tests.core.plans._support import account, at, epoch, event, reading
from tests.core.usage._support import user


HALF_DAY = 12 * 60


def _series(uid, cred, values, *, start=-6, key="5h", model="claude-fable-5-2"):
    for i, pct in enumerate(values, start):
        t = i * HALF_DAY
        window = {"k": key, "span": 18000, "reset": epoch(t + 300)}
        reading(cred, t, [{**window, "pct": 0}])
        for j in range(1, 6):
            event(uid, cred, t + j, 400_000, model=model)
        reading(cred, t + 60, [{**window, "pct": pct}], invokes=5)


def _account(exclusive=False):
    uid, cred = account()
    catalog.ensure_seed()
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "claude", "max_5x", at(-7 * HALF_DAY))
    catalog.set_account(cred, plan_id=None, price_micros=None, period_months=None, fuse_only=exclusive)
    return uid, cred


def test_busy_weekly_meter_detects_a_cut_without_waiting_for_another_reset(fresh_db):
    uid, cred = _account(exclusive=True)
    db.execute("UPDATE credential_plans SET started_at=? WHERE credential_id=?", (at(-15 * HALF_DAY), cred))
    # Five comparable observations in one week, then three over the next
    # 24h. No reset, request or polling interval is counted twice.
    for start, step, n in [(-14, 15, 5), (0, 30, 3)]:
        window = {"k": "m:seven_day_fable", "span": 604800, "reset": epoch((start + 14) * HALF_DAY)}
        reading(cred, start * HALF_DAY, [{**window, "pct": 0}])
        for i in range(n):
            t = (start + i * (3 if start else 1)) * HALF_DAY
            for j in range(1, 6):
                event(uid, cred, t + j, 300_000, model="claude-fable-5-2")
            reading(cred, t + 60, [{**window, "pct": (i + 1) * step}], invokes=(i + 1) * 5)
    cycles.build(cred)
    (change,) = changes.history(cred)
    assert change["percent"] == -50 and change["samples"] == 3


@pytest.mark.parametrize("key,minutes", [("5h", 300), ("1d", 1440)])
def test_daily_chatgpt_work_burning_quota_30_percent_faster_is_detected_incrementally(fresh_db, monkeypatch, key, minutes):
    uid, cred = account("chatgpt")
    catalog.ensure_seed()
    day = 2 * HALF_DAY
    monkeypatch.setattr(cycles.time, "time", lambda: epoch(10 * day))
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "chatgpt", "plus", at(0))
    for i, pct in enumerate([20] * 5 + [26] * 5):
        t = i * day
        window = {"k": key, "span": minutes * 60, "reset": epoch(t + minutes)}
        reading(cred, t, [{**window, "pct": 0}], plan="plus", invokes=i * 5)
        for j in range(1, 6):
            event(uid, cred, t + j, 40_000, model="gpt-5.4", prompt=10_000, output=1000)
        reading(cred, t + 60, [{**window, "pct": pct}], plan="plus", invokes=(i + 1) * 5)

    assert cycles.build(cred) == 8  # The two older days are evidence only.
    assert db.fetchone("SELECT MIN(start_at) AS t FROM quota_cycles WHERE credential_id=?", (cred,))["t"] == at(2 * day)
    (cut,) = changes.history(cred)
    assert (cut["k"], cut["percent"], cut["baseline"], cut["samples"], cut["from"]) == (key, -23.1, 5, 5, epoch(5 * day))
    assert cycles.build(cred, full=True) == 10
    assert cycles.build(cred) == 8
    assert changes.history(cred) == [cut]
    assert db.fetchone("SELECT COUNT(*) AS n FROM quota_cycles WHERE credential_id=?", (cred,))["n"] == 10


def test_zai_rolling_meter_detects_50_percent_faster_burn_for_the_same_model(fresh_db, monkeypatch):
    from tests.core.plans import _support

    # Midnight and noon UTC stay outside Z.AI's weekday peak hours.
    monkeypatch.setattr(_support, "T0", _support.T0.replace(hour=0, minute=0, second=0))
    monkeypatch.setattr(cycles.time, "time", lambda: epoch(4 * HALF_DAY))
    uid, cred = account("zai")
    catalog.ensure_seed()
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "zai", "pro", at(-7 * HALF_DAY))
    _series(uid, cred, [20] * 5 + [30] * 5, model="glm-5.4")
    cycles.build(cred)
    (change,) = changes.history(cred)
    assert change["percent"] == -33.3 and change["tokens"] == [27500, 18333]


def test_log_survives_rebuilds_retention_and_range_filters_and_stays_private(fresh_db):
    uid, cred = _account()
    _series(uid, cred, [20] * 5 + [40] * 4)
    cycles.build(cred)
    assert not changes.history(cred)
    _series(uid, cred, [40], start=3)
    cycles.build(cred)
    cycles.build(cred, full=True)
    (cut,) = changes.history(cred)
    assert cut["percent"] == -50 and cut["usd"] == [10, 5] and cut["tokens"] == [27500, 13750]
    assert cut["samples"] == 5 and cut["requests"] == 25 and cut["plan"] == "Max"
    db.execute("DELETE FROM quota_readings WHERE credential_id=?", (cred,))
    db.execute("DELETE FROM quota_cycles WHERE credential_id=?", (cred,))
    outsider = user("outsider@core.test")
    assert "through" not in json.dumps(views.page(outsider, False))
    for viewer, admin in [(uid, False), (outsider, True)]:
        (a,) = views.page(viewer, admin, 7)["accounts"]
        assert a["changes"] == [{**cut, "label": "5-hour"}]


def test_a_recovery_is_another_entry_not_repeated_alerts(fresh_db, monkeypatch):
    uid, cred = _account(exclusive=True)
    _series(uid, cred, [20] * 5 + [40] * 5, key="m:seven_day_fable")
    cycles.build(cred)
    _series(uid, cred, [20] * 3, start=4, key="m:seven_day_fable")
    monkeypatch.setattr(cycles.time, "time", lambda: epoch(7 * HALF_DAY))
    cycles.build(cred)
    cycles.build(cred)
    assert [e["percent"] for e in changes.history(cred)] == [100, -50]


@pytest.mark.parametrize("case", ["model", "cache", "price", "output", "partial", "outside", "unpriced", "plan", "cap"])
def test_confounds_do_not_log_a_cut(fresh_db, case):
    uid, cred = _account()
    _series(uid, cred, [20] * 5 + [40] * 5)
    after = at(-HALF_DAY)
    change = {"model": "model='claude-opus-5-5'", "cache": "cached_tokens=700",
              "price": "estimated_cost_micros=300000", "output": "output_tokens=600, prompt_tokens=500",
              "partial": "usage_status='partial'", "unpriced": "pricing_known=0"}
    if case in change:
        db.execute(f"UPDATE usage_events SET {change[case]} WHERE credential_id=? AND created_at>=?", (cred, after))
    elif case == "outside":
        reading(cred, 100, [{"k": "5h", "span": 18000, "reset": epoch(300), "pct": 61}], invokes=5)
    elif case == "plan":
        with db.tx() as conn:
            catalog.note_plan(conn, cred, "claude", "max_20x", after)
    else:
        db.execute("UPDATE quota_readings SET windows=REPLACE(windows, 'pct\": 40', 'pct\": 100') WHERE credential_id=?", (cred,))
    cycles.build(cred)
    assert not changes.history(cred)


@pytest.mark.parametrize("recent,expected", [([20.5] * 5, None), ([22] * 5, None), ([20, 20, 45, 20, 20], None),
                                              ([40, 40, 40, 40, 20], None), ([16] * 5, 25), ([40] * 5, -50)])
def test_variations_and_transient_spikes(fresh_db, recent, expected):
    uid, cred = _account()
    _series(uid, cred, [20, 19.8, 20.1, 20.3, 19.9] + recent)
    cycles.build(cred)
    assert [e["percent"] for e in changes.history(cred)] == ([] if expected is None else [expected])
