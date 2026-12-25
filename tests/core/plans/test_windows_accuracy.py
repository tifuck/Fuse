"""Quota evidence stays within a meter's observed lifetime and allowance."""

import json

import pytest

from app import db
from app.plan_usage import catalog, cycles, views, windows
from ._support import account, at, epoch, event, read, reading

DAY = 1440


def _win(pct, reset=300, k="5h", span=18000):
    return {"k": k, "span": span, "pct": pct, "reset": epoch(reset) if reset is not None else None}


def _cycles(cred, k="5h"):
    cycles.build(cred)
    return db.fetchall("SELECT * FROM quota_cycles WHERE credential_id=? AND k=? ORDER BY start_at", (cred, k))


def test_capture_keeps_the_second_omission_but_not_more_identical_reads(fresh_db):
    _, cred = account()
    week = {"id": "seven_day", "percent": 10}
    five = {"id": "five_hour", "percent": 15}
    for meters in ([week, five], [week], [week], [week]):
        read(cred, {"windows": meters})
    rows = db.fetchall("SELECT taken_at, windows FROM quota_readings WHERE credential_id=? ORDER BY id", (cred,))
    assert len(rows) == 3
    assert set(windows.current_keys(rows[:2])) == {"5h", "7d"}
    assert set(windows.current_keys(rows)) == {"7d"}


def test_missing_read_and_invalid_reply_do_not_retire_a_meter():
    row = lambda t, *keys: {"taken_at": at(t), "windows": json.dumps([_win(10, k=k) for k in keys])}
    rows = [row(0, "5h", "7d"), row(1, "7d"), {"taken_at": at(2), "windows": "{"}]
    assert windows.current_keys(rows) == {"5h": at(0), "7d": at(0)}
    assert windows.current_keys([*rows, row(3, "7d"), row(4, "5h", "7d")]) == {"5h": at(4), "7d": at(0)}


def test_a_returning_meter_with_the_same_deadline_excludes_the_gap(fresh_db):
    uid, cred = account()
    for t, pct in [(0, 0), (10, 10), (20, None), (30, None), (40, 60), (50, 80)]:
        meters = [_win(0, 7 * DAY, "7d", 604800)]
        if pct is not None:
            meters.append(_win(pct))
        reading(cred, t, meters)
    for t, cost in [(5, 1000), (25, 9000), (45, 2000)]:
        event(uid, cred, t, cost)
    before, after = _cycles(cred)
    assert (before["closed"], before["cost_clean"], before["pct_clean"]) == (1, 1000, 10)
    assert (after["start_at"], after["cost_clean"], after["pct_clean"], after["reset_pct"]) == (at(40), 2000, 20, None)


def test_a_new_meter_does_not_inherit_a_siblings_observation_period(fresh_db):
    uid, cred = account()
    week = _win(0, 7 * DAY, "7d", 604800)
    reading(cred, -10, [week])
    event(uid, cred, 5, 9000)
    reading(cred, 10, [week, _win(40)])
    event(uid, cred, 15, 1000)
    reading(cred, 20, [week, _win(50)])
    (cycle,) = _cycles(cred)
    assert (cycle["start_at"], cycle["pct_clean"], cycle["cost_clean"]) == (at(10), 10, 1000)


def test_a_reported_capacity_change_is_not_free_quota(fresh_db):
    _, cred = account("zai")
    for t, pct, cap in [(0, 0, 100), (10, 60, 100), (20, 30, 200), (30, 50, 200)]:
        (meter,) = windows.normalize({"windows": [{"id": "five_hour", "percent": pct, "cap": cap, "reset_at": epoch(300)}]})
        reading(cred, t, [meter])
    before, after = _cycles(cred)
    assert (before["pct_total"], after["pct_total"], after["reset_pct"]) == (60, 20, None)


def test_google_display_name_and_tier_id_do_not_split_usage_but_an_upgrade_does(fresh_db):
    uid, cred = account("antigravity")
    for t, pct, plan in [(0, 0, "google ai pro"), (10, 20, "g1-pro-tier"),
                         (20, 5, "g1-ultra-lite-tier"), (30, 15, "g1-ultra-lite-tier")]:
        reading(cred, t, [_win(pct)], plan=plan)
    event(uid, cred, 5, 1000)
    event(uid, cred, 25, 2000)
    before, after = _cycles(cred)
    assert (before["pct_clean"], after["pct_clean"], after["start_kind"]) == (20, 10, "plan")
    assert not windows.same_plan("g1-ultra-lite-tier", "g1-ultra-tier")


@pytest.mark.parametrize("deadline", [None, 300, 320])
def test_small_reset_seen_idle_is_counted_once_at_next_first_use(fresh_db, deadline):
    uid, cred = account("chatgpt")
    reading(cred, 0, [_win(0)])
    event(uid, cred, 5, 1000)
    reading(cred, 10, [_win(1)])
    reading(cred, 20, [_win(0, deadline)])
    assert [r["reset_pct"] for r in _cycles(cred)] == [None, 1]
    event(uid, cred, 30, 9000)
    event(uid, cred, 400, 2000)
    reading(cred, 410, [_win(20, 700)])
    before, after = _cycles(cred)
    assert before["closed"] and before["reset_pct"] is None
    assert (after["reset_pct"], after["start_at"], after["cost_clean"]) == (1, at(400), 2000)


def test_repeated_idle_reads_transfer_one_reset_without_idle_traffic(fresh_db):
    uid, cred = account("chatgpt")
    for t, pct in [(0, 0), (10, 60), (20, 0), (30, 0)]:
        reading(cred, t, [_win(pct)])
    event(uid, cred, 25, 9000)
    event(uid, cred, 45, 1000)
    reading(cred, 50, [_win(10, 340)])
    before, after = _cycles(cred)
    assert before["reset_pct"] is None
    assert (after["reset_pct"], after["start_at"], after["cost_clean"]) == (60, at(40), 1000)


def test_moved_deadline_distinguishes_partial_return_from_full_grants_near_expiry(fresh_db):
    _, cred = account("chatgpt")
    for t, pct, deadline in [(0, 0, 300), (10, 60, 300), (20, 25, 305), (30, 35, 305),
                             (298, 40, 595), (315, 45, 610), (335, 50, 630)]:
        reading(cred, t, [_win(pct, deadline)])
    rows = _cycles(cred)
    assert [(r["rolling"], r["reset_pct"], r["pct_total"]) for r in rows] == [
        (0, None, 60), (0, 35, 10), (0, 35, 40), (0, 40, 45), (0, 45, 50)]


@pytest.mark.parametrize("k", ["m:gpt_5_4", "m:gpt_5_4_weekly", "m:gpt_5_4_5_hour", "m:gpt_5_4_limit", "m:gpt_5_4_limit_weekly"])
def test_explicit_model_limit_does_not_count_a_variant(fresh_db, k):
    uid, cred = account("chatgpt")
    reading(cred, 0, [_win(0, k=k)])
    event(uid, cred, 5, 1000, model="gpt-5.4")
    event(uid, cred, 6, 8000, model="gpt-5.4-mini")
    reading(cred, 10, [_win(20, k=k)])
    (cycle,) = _cycles(cred, k)
    assert (cycle["events"], cycle["cost_clean"]) == (1, 1000)


def test_last_capped_reading_still_blocks_unmoving_sibling(fresh_db):
    uid, cred = account()
    week = _win(20, 7 * DAY, "7d", 604800)
    reading(cred, 0, [_win(0), {**week, "pct": 0}])
    event(uid, cred, 5, 1000)
    reading(cred, 10, [_win(100), week])
    event(uid, cred, 15, 9000)
    reading(cred, 20, [week])
    (cycle,) = _cycles(cred, "7d")
    assert (cycle["pct_clean"], cycle["cost_clean"]) == (20, 1000)


@pytest.mark.parametrize("deadline, next_deadline, expected", [(30, None, 30), (300, 330, 30), (300, 300, 20)])
def test_sibling_cap_excludes_the_reset_second_but_includes_an_ordinary_poll(fresh_db, deadline, next_deadline, expected):
    uid, cred = account()
    week = _win(0, 7 * DAY, "7d", 604800)
    reading(cred, 0, [_win(100, deadline), week])
    event(uid, cred, 30 - 1 / 60, 9_000_000)
    event(uid, cred, 30, 1_000_000)
    reading(cred, 30, [week, _win(0, next_deadline)] if next_deadline else [week])
    event(uid, cred, 35, 2_000_000)
    reading(cred, 40, [{**week, "pct": 10}])
    (cycle,) = _cycles(cred, "7d")
    assert views.capacity([cycle])["usd"] == expected


def test_incremental_pass_sees_a_long_meter_missing_from_the_latest_read(fresh_db):
    uid, cred = account()
    for t, pct in [(-20 * DAY, 0), (-5 * DAY, 10), (0, 30)]:
        reading(cred, t, [_win(pct, 10 * DAY, "30d", 30 * 86400)])
    event(uid, cred, -18 * DAY, 1000)
    event(uid, cred, -3 * DAY, 2000)
    reading(cred, 10, [_win(0)])
    (cycle,) = _cycles(cred, "30d")
    assert (cycle["start_at"], cycle["pct_clean"], cycle["cost_clean"]) == (at(-20 * DAY), 30, 3000)


@pytest.mark.parametrize("rolling", [False, True])
def test_open_split_cycle_closes_at_real_deadline_without_a_new_read(fresh_db, monkeypatch, rolling):
    now = 50
    monkeypatch.setattr(cycles.time, "time", lambda: epoch(now))
    _, cred = account()
    for t, pct in [(0, 0), (10, 30), (20, 60), (30, 15), (40, 25)]:
        reading(cred, t, [_win(pct, t + 300 if rolling else 300)])
    sql = "SELECT closed FROM quota_cycles WHERE credential_id=? ORDER BY start_at"
    assert cycles.build_due() == 1
    assert [r["closed"] for r in db.fetchall(sql, (cred,))] == [1, 0]
    assert cycles.build_due() == 0
    now = 300
    assert cycles.build_due() == 1
    assert [r["closed"] for r in db.fetchall(sql, (cred,))] == [1, 1]
    assert cycles.build_due() == 0


def test_a_retry_without_retained_readings_is_retired(fresh_db, monkeypatch):
    _, cred = account()
    reading(cred, 0, [_win(10)])
    monkeypatch.setattr(cycles, "build", lambda cred_id, *, full: None)
    assert cycles.build_due() == 1
    db.execute("DELETE FROM quota_readings WHERE credential_id=?", (cred,))
    assert cycles.build_due() == 0
    assert not db.fetchone("SELECT value FROM schema_meta WHERE key=?", (cycles.RETRY_KEY,))


def test_finer_tier_during_a_full_build_requeues_only_that_account(fresh_db, monkeypatch):
    catalog.ensure_seed()
    _, cred = account()
    _, other = account()
    for cid in (cred, other):
        reading(cid, 0, [_win(10)])
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "claude", "", at(0))
        catalog.note_plan(conn, cred, "claude", "max", at(1))
    calls = []

    def build(cred_id, *, full):
        calls.append((cred_id, full))
        if cred_id == cred:
            with db.tx() as conn:
                catalog.note_plan(conn, cred, "claude", "max_20x", at(2))
        return 0

    monkeypatch.setattr(cycles, "build", build)
    assert cycles.build_due() == 2
    calls.clear()
    assert cycles.build_due() == 1
    assert calls == [(cred, True)]
    assert cycles.build_due() == 0


@pytest.mark.parametrize("deferred", [False, True])
def test_only_failed_or_deferred_credentials_repeat_a_full_build(fresh_db, monkeypatch, deferred):
    monkeypatch.setattr(cycles, "_last_id", 0)
    ids = []
    for model in ("a", "b"):
        uid, cred = account()
        ids.append(cred)
        reading(cred, -30 * DAY, [_win(0, -30 * DAY + 300)])
        event(uid, cred, -30 * DAY + 5, 1000, model=model)
        reading(cred, -30 * DAY + 10, [_win(10, -30 * DAY + 300)])
    if deferred:
        marker = db._reprice_marker("claude", "a")
        db.execute("INSERT INTO schema_meta(key, value) VALUES (?, ?)", (marker, json.dumps(["claude", "a"])))
    original = cycles.build

    def build(cred_id, *, full):
        if not deferred and cred_id == ids[0]:
            raise RuntimeError("failed measurement")
        return original(cred_id, full=full)

    monkeypatch.setattr(cycles, "build", build)
    assert cycles.build_due() == 2
    assert [r["credential_id"] for r in db.fetchall("SELECT credential_id FROM quota_cycles")] == ids[1:]
    if deferred:
        db.execute("DELETE FROM schema_meta WHERE key=?", (marker,))
    monkeypatch.setattr(cycles, "build", original)
    assert cycles.build_due() == 1
    assert {r["credential_id"] for r in db.fetchall("SELECT credential_id FROM quota_cycles")} == set(ids)
    assert cycles.build_due() == 0
