"""Scheduler retries, task edits, proposal cards and interrupted installs."""
from unittest.mock import AsyncMock, patch

import pytest

from app import chat_runs, chat_store, chats, db, schedules, task_watches
from tests.core.helpers import quick_user, run_async

from ._support import add_fire, at, clock, fire_row, make_host, make_project, make_schedule, stored, unlock_vault
from .test_schedule_fires import SLOT, T0, picked
from .test_task_watches import checked, make_watch


def test_locked_one_shot_survives_restart_then_overlap_past_grace(fresh_db):
    uid = quick_user()
    host = make_host(uid, auth_type="password")
    project = make_project(uid, host)
    with clock(T0):
        item = make_schedule(uid, target="project", project_id=project, recur_kind="once", once_at=SLOT)
    sid = item["id"]
    add_fire(item, SLOT, "vault_locked", started_at=SLOT)
    unlock_vault(uid)
    thread = chats.create_thread(uid, model="offline", kind="project", host_id=host, project_id=project, schedule_id=sid)
    pk = chats.resolve_thread_pk(uid, thread["id"])
    db.execute("UPDATE chat_schedules SET thread_id=? WHERE id=?", (pk, sid))
    busy = chat_store.start_turn(uid, pk, "busy", None, None)["run"]
    with clock("2030-03-04T14:00:00Z"):
        assert schedules._claim_due()[0]  # process dies here, before admission
    with picked(), patch.object(chat_runs, "start", AsyncMock()) as launch, patch("app.push.notify_user", AsyncMock()):
        with clock("2030-03-04T14:05:00Z"):
            run_async(schedules.tick())
        assert stored(sid)["enabled"] and fire_row(sid, SLOT)["status"] == "vault_locked"
        chat_store.finish_run(busy["id"], busy["message"], "completed")
        with clock("2030-03-04T14:10:00Z"):
            run_async(schedules.tick())
    launch.assert_awaited_once()
    assert fire_row(sid, SLOT)["run_id"] and not stored(sid)["enabled"]


def test_changing_check_interval_reschedules_without_losing_baseline(fresh_db):
    uid = quick_user()
    with patch.object(task_watches, "utcnow", return_value=at(T0)):
        item = make_watch(uid, make_host(uid), condition="changed", pattern="", every_seconds=86400)
        checked(item, {"exit": 0, "out": "baseline", "error": ""})
        edited = schedules.patch_schedule(uid, item["id"], {"watch": {"every_seconds": 90}})
        renamed = schedules.patch_schedule(uid, item["id"], {"name": "renamed"})
    assert edited["watch"]["last_hash"]
    assert renamed["watch"] == edited["watch"]
    assert renamed["watch"]["next_check_at"] == "2030-03-04T06:01:30Z"
    assert "1 min 30 s" in schedules.public(renamed)["when"]


def test_ended_once_needs_a_new_instant_to_reactivate(fresh_db):
    uid = quick_user()
    with clock(T0):
        item = make_schedule(uid, recur_kind="once", once_at=SLOT, enabled=False)
    with clock(SLOT):
        assert not schedules.patch_schedule(uid, item["id"], {"name": "renamed"})["enabled"]
        with pytest.raises(schedules.ScheduleError, match="future"):
            schedules.patch_schedule(uid, item["id"], {"enabled": True})
        future = "2030-03-05T07:00:00Z"
        revived = schedules.patch_schedule(uid, item["id"], {"enabled": True, "once_at": future})
    assert revived["next_fire_at"] == future and revived["enabled"]
