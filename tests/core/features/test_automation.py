"""Schedule delivery, probe claims and draft resolution across commit boundaries."""
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest

from app import chat_checkpoint, chat_runs, chat_store, chats, db, schedules, task_proposals, task_watches
from app.web.schedules import _preview
from tests.core.helpers import quick_user, run_async
from tests.core.threads.test_lock_order import _race

from ._support import add_fire, clock, fire_row, fires, make_host, make_project, make_schedule, stored
from .test_schedule_fires import SLOT, T0, hourly, picked
from .test_task_proposals import draft, thread
from .test_task_watches import checked, make_watch, watch_state


def test_run_commit_consumes_the_slot_and_count_even_before_launch(fresh_db):
    uid = quick_user()
    item = hourly(uid, max_fires=1)
    fire = add_fire(item, SLOT)
    chat = chats.create_thread(uid, model="offline")
    run = chat_store.start_turn(uid, chat["id"], "hi", None, None, auto=True, scheduled=True,
                                schedule_id=item["id"], schedule_slot=SLOT)["run"]
    row = stored(item["id"])
    assert (row["fire_count"], row["enabled"], row["next_fire_at"], row["last_run_id"]) == (1, 0, None, run["id"])
    chat_store.finish_run(run["id"], run["message"], "completed")
    schedules._finish_fire(item, fire, "running", "", None, run["id"], consume=True)
    schedules.reconcile()
    assert stored(item["id"])["fire_count"] == 1
    assert fire_row(item["id"], SLOT)["status"] == "completed"


def test_watch_commit_survives_a_lost_response_and_an_immediate_failure(fresh_db):
    uid = quick_user()
    item = make_watch(uid, make_host(uid), condition="changed")
    checked(item, {"exit": 0, "out": "old", "error": ""})
    old = watch_state(item)

    async def finish(_request, _user, run):
        chat_store.finish_run(run["id"], run["message"], "failed")

    with patch.object(task_watches, "probe", AsyncMock(return_value={"exit": 0, "out": "new", "error": ""})), \
            picked(), patch.object(chat_runs, "start", finish), \
            patch.object(task_watches, "_store", side_effect=RuntimeError("lost response")):
        with pytest.raises(RuntimeError, match="lost response"):
            run_async(task_watches.check(schedules.get_schedule(uid, item["id"])))
    row = watch_state(item)
    assert row["last_fired_at"] and row["last_hash"] != old["last_hash"] and row["last_output"] == "new"
    assert row["checking_at"] is None and stored(item["id"])["fire_count"] == 1
    assert fires(item["id"])[0]["status"] == stored(item["id"])["last_status"] == "failed"


@pytest.mark.parametrize("during_pick", [True, False])
def test_retarget_before_delivery_or_admission_never_runs_the_old_prompt(fresh_db, during_pick):
    uid = quick_user()
    project = make_project(uid, make_host(uid))
    item = hourly(uid)
    real_start = chat_store.start_turn

    def edit():
        schedules.patch_schedule(uid, item["id"], {"target": "project", "project_id": project, "prompt": "new"})

    async def pick(*args, **kwargs):
        if during_pick:
            edit()
        return object()

    def start(*args, **kwargs):
        edit()
        return real_start(*args, **kwargs)

    with clock(SLOT), patch("app.sources.pick", pick), patch.object(chat_store, "start_turn", start), \
            patch.object(chat_runs, "start", AsyncMock()) as launch:
        run_async(schedules.tick())
    launch.assert_not_awaited()
    assert not db.fetchone("SELECT id FROM chat_runs WHERE user_id=?", (uid,))
    row = stored(item["id"])
    assert (row["thread_id"], row["project_id"], row["fire_count"], row["next_fire_at"]) == (None, project, 0, SLOT)


def test_completion_after_edit_updates_only_its_history(fresh_db):
    uid = quick_user()
    item = hourly(uid)
    with clock(SLOT), picked(), patch.object(chat_runs, "start", AsyncMock()):
        run_async(schedules.tick())
    run = chat_store.get_run(uid, stored(item["id"])["last_run_id"])
    edited = schedules.patch_schedule(uid, item["id"], {"prompt": "new"})
    chat_store.finish_run(run["id"], dict(run["message"], error="old failure"), "failed")
    schedules.reconcile()
    assert fire_row(item["id"], SLOT)["status"] == "failed"
    assert stored(item["id"])["last_status"] == edited["last_status"] == ""
    assert stored(item["id"])["last_error"] == ""


def test_manual_check_cannot_take_a_live_probe_claim(fresh_db):
    uid = quick_user()
    item = make_watch(uid, make_host(uid))
    [claimed] = task_watches._claim(1)
    with patch.object(task_watches, "probe", AsyncMock()) as probe, pytest.raises(schedules.ScheduleError) as busy:
        run_async(task_watches.check(schedules.get_schedule(uid, item["id"]), fire=False))
    assert busy.value.status_code == 409
    probe.assert_not_awaited()
    assert watch_state(item)["checking_at"] == claimed["_claim"]


@pytest.mark.parametrize("manual", [True, False])
def test_a_replaced_probe_neither_fires_nor_releases_the_new_claim(fresh_db, manual):
    uid = quick_user()
    item = make_watch(uid, make_host(uid))

    async def replace(*args):
        schedules.patch_schedule(uid, item["id"], {"watch": {"command": "uptime"}})
        [new] = task_watches._claim(1)
        assert new["watch"]["command"] == "uptime"
        return {"exit": 0, "out": "failed", "error": ""}

    with patch.object(task_watches, "probe", replace), patch.object(schedules, "fire_event", AsyncMock()) as fire:
        run_async(task_watches.check(item, fire=not manual))
    fire.assert_not_awaited()
    row = watch_state(item)
    assert row["checking_at"] and not row["last_check_at"] and not row["last_output"]


def test_manual_checks_share_the_running_limit(fresh_db):
    uid = quick_user()
    item = make_watch(uid, make_host(uid))
    with patch.dict(task_watches._running, {uid: task_watches.USER_CHECKS}), \
            pytest.raises(schedules.ScheduleError) as full:
        run_async(task_watches.check(item, fire=False))
    assert full.value.status_code == 429
    assert not watch_state(item)["checking_at"]


def test_manual_check_leaves_automatic_baseline_and_cadence_alone(fresh_db):
    uid = quick_user()
    item = make_watch(uid, make_host(uid), condition="changed")
    checked(item, {"exit": 0, "out": "old", "error": ""})
    old = watch_state(item)
    with patch.object(task_watches, "probe", AsyncMock(return_value={"exit": 0, "out": "new", "error": ""})):
        assert run_async(task_watches.check(item, fire=False))["hit"]
    row = watch_state(item)
    assert (row["last_hash"], row["next_check_at"]) == (old["last_hash"], old["next_check_at"])


@pytest.mark.parametrize("clipped,out", [(True, "partial"), (False, "partial\n[fuse-agent: output truncated]\n")])
def test_truncated_output_is_not_a_negative_match(fresh_db, clipped, out):
    uid = quick_user()
    item = make_watch(uid, make_host(uid), condition="no_match")
    with patch("app.agent_hub.is_online", return_value=True), \
            patch("app.workspace._tool_exec", AsyncMock(return_value={"exit": 0, "out": out, "clipped": clipped})), \
            patch.object(schedules, "fire_event", AsyncMock()) as fire:
        result = run_async(task_watches.check(item))
    fire.assert_not_awaited()
    assert "truncated" in result["error"] and not watch_state(item)["last_hash"]


@pytest.mark.parametrize("change", [{"watch": {"command": "uptime"}}, {"recur_kind": "every", "every_seconds": 900}])
def test_replacing_a_broken_check_clears_its_failure(fresh_db, change):
    uid = quick_user()
    item = make_watch(uid, make_host(uid))
    with patch.object(task_watches, "FAIL_ALERT", 1), patch.object(task_watches, "_notify"):
        checked(item, {"exit": None, "error": "offline", "out": ""})
    assert schedules.failure_count(uid) == 1
    edited = schedules.patch_schedule(uid, item["id"], change)
    assert edited["last_status"] == edited["last_error"] == "" and schedules.failure_count(uid) == 0


def test_concurrent_creation_and_conversion_share_the_watch_limit(fresh_db):
    uid = quick_user()
    item = make_schedule(uid)
    host = make_host(uid)
    conversion = {"recur_kind": "watch", "watch": {"host_id": host, "command": "uptime", "condition": "changed"}}

    def convert():
        with pytest.raises(schedules.ScheduleError, match="watch limit"):
            schedules.patch_schedule(uid, item["id"], conversion)

    with patch.object(task_watches, "MAX_WATCHES", 1):
        _race(lambda: make_watch(uid, host), (schedules, "_public_id"), convert)
    assert stored(item["id"])["recur_kind"] == "every"


@pytest.mark.parametrize("when", [SLOT, "2030-03-04T07:00:04Z"])
def test_editor_and_tick_honor_the_last_inclusive_slot(fresh_db, when):
    uid = quick_user()
    with clock(T0):
        item = make_schedule(uid, max_fires=2, ends_at=SLOT, tools=[])
    with clock("2030-03-04T06:55:00Z"):
        assert _preview(uid, {"id": item["public_id"], "name": "new"})[1] == [SLOT]
        edited = schedules.patch_schedule(uid, item["id"], {"name": "new"})
        assert (edited["ends_at"], edited["max_fires"], edited["tools"]) == (SLOT, 2, [])
        with pytest.raises(schedules.ScheduleError, match="before the first run"):
            schedules.patch_schedule(uid, item["id"], {"every_seconds": 1800})
    with clock(when), picked(), patch.object(chat_runs, "start", AsyncMock()):
        run_async(schedules.tick())
    assert fire_row(item["id"], SLOT)["run_id"] and not stored(item["id"])["enabled"]


def test_proposal_commit_ack_loss_cannot_reopen_the_draft(fresh_db):
    uid = quick_user()
    card = draft(uid, thread(uid))
    real_transaction = chat_store.transaction

    @contextmanager
    def lost_ack():
        with real_transaction() as conn:
            yield conn
        raise RuntimeError("lost response")

    with patch.object(chat_store, "transaction", lost_ack), pytest.raises(RuntimeError, match="lost response"):
        task_proposals.confirm(uid, card["id"])
    [saved] = schedules.list_schedules(uid)
    assert task_proposals.get(uid, card["id"])["card"]["schedule_id"] == saved["public_id"]
    with pytest.raises(schedules.ScheduleError, match="not pending"):
        task_proposals.confirm(uid, card["id"])
    assert len(schedules.list_schedules(uid)) == 1


def test_watch_draft_discloses_working_directory_cooldown_and_coding(fresh_db):
    uid = quick_user()
    make_host(uid)
    card = draft(uid, thread(uid), trigger={"kind": "watch"}, allow_coding=True, watch={
        "host": "box", "command": "uptime", "cwd": "/srv/app", "condition": "changed", "cooldown_minutes": 20})
    assert (card["watch_cwd"], card["watch_cooldown"], card["allow_coding"]) == ("/srv/app", 1200, True)


def test_project_watch_card_preserves_full_pattern_target_and_stop_rule(fresh_db):
    uid = quick_user()
    alias, name, pattern = "h" * 40, "p" * 80, "a" * 1999 + "$"
    pid = make_project(uid, make_host(uid, alias), name=name)
    card = draft(uid, thread(uid), trigger={"kind": "watch"}, target="project", project=pid,
                 allow_coding=False, max_runs=3, watch={
                     "host": alias, "command": "uptime", "condition": "match", "pattern": pattern})
    assert pattern in card["watch_rule"] and pattern in card["when"] and "at most 3 runs" in card["when"]
    assert card["target"] == f"{name} · {alias}" and card["allow_coding"] is True
    [saved] = chats._parse_permissions([card])
    for key in ("target", "when", "watch_command", "watch_cwd", "watch_rule", "watch_cooldown", "allow_coding"):
        assert saved[key] == card[key]


def test_resume_reopens_the_same_fire_without_double_counting(fresh_db):
    uid = quick_user()
    item = hourly(uid)
    with clock(SLOT), picked(), patch.object(chat_runs, "start", AsyncMock()):
        run_async(schedules.tick())
    run = chat_store.get_run(uid, stored(item["id"])["last_run_id"])
    chat_checkpoint.save_turn_progress(run["id"], run["request"]["messages"])
    chat_store.finish_run(run["id"], dict(run["message"], error="stopped"), "interrupted")
    assert chat_store.resume_run(uid, run["id"])["status"] == "queued"
    fire = fire_row(item["id"], SLOT)
    assert (fire["status"], fire["error"], fire["finished_at"]) == ("running", "", None)
    assert stored(item["id"])["last_status"] == "running"
    chat_store.finish_run(run["id"], run["message"], "completed")
    assert fire_row(item["id"], SLOT)["status"] == stored(item["id"])["last_status"] == "completed"
    assert stored(item["id"])["fire_count"] == 1
