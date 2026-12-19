"""Scheduler retries, task edits, proposal cards and interrupted installs."""
from unittest.mock import AsyncMock, patch

import pytest

from app import (artifacts, chat_runs, chat_store, chats, db, schedules, skill_install, skill_proposals, skills,
                 task_proposals, task_watches)
from tests.core.helpers import quick_user, run_async

from ._support import add_fire, at, clock, fire_row, make_host, make_project, make_schedule, stored, unlock_vault
from .test_schedule_fires import SLOT, T0, picked
from .test_task_proposals import draft, thread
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


def test_archive_during_artifact_validation_prevents_publication(fresh_db, monkeypatch):
    uid = quick_user()
    ident = artifacts.create(uid, title="Page", html="first")["identifier"]
    validate = artifacts._check_content

    def archive(*args, **kwargs):
        artifacts.set_archived(uid, ident, True)
        return validate(*args, **kwargs)

    monkeypatch.setattr(artifacts, "_check_content", archive)
    with pytest.raises(artifacts.ArtifactError, match="archived"):
        artifacts.update(uid, ident, html="second")
    assert artifacts.get_owned(uid, ident)["current_version"] == 1


def test_first_install_without_a_committed_row_can_be_retried(fresh_db, skills_dir):
    uid = quick_user()
    files = {"SKILL.md": b"---\nname: sample\ndescription: Sample\n---\nBody\n"}
    skill_install.persist_tree(uid, "sample", files)

    def sweep():
        return skill_install.sweep_partial_swaps(
            skills_dir, lambda user, slug: (skills.get_row(user, slug) or {}).get("content_hash"))

    assert sweep() == [f"{uid}/sample"]
    skills.install_files(uid, files, origin="github", source="example/sample", replace=False)
    assert not sweep()
    assert "Body" in skills.load(uid, "sample")


def test_projection_reconciles_cards_decided_before_the_reply_is_stored(fresh_db, skills_dir):
    uid = quick_user()
    tid = thread(uid)
    task = draft(uid, tid)
    item = skill_proposals.create(uid, thread_id=tid, name="sample", description="Before", body="Instructions")
    discarded = draft(uid, tid)
    messages = [{"permissions": [task, skill_proposals.public_card(item), discarded]}]
    saved = task_proposals.confirm(uid, task["id"])
    skill_proposals.confirm_proposal(uid, item["id"], {"description": "After", "enable": False})
    task_proposals.reject(uid, discarded["id"])
    with db.tx() as conn:
        skill_proposals.settle_cards(conn, uid, tid, messages)
    task, skill, discarded = messages[0]["permissions"]
    assert (task["status"], task["schedule_id"]) == ("saved", saved["schedule_id"])
    assert (skill["status"], skill["description"], skill["enable"]) == ("saved", "After", False)
    assert discarded["status"] == "rejected"


def test_resolved_live_card_stays_resolved_after_finalization(fresh_db):
    uid = quick_user()
    tid = thread(uid)
    run = chat_store.start_turn(uid, tid, "make a task", None, None)["run"]
    card = draft(uid, tid)
    task_proposals.reject(uid, card["id"])
    chat_store.finish_run(run["id"], {"content": "Here", "permissions": [card]}, "completed")
    message = chats.get_thread(uid, tid)["messages"][-1]
    assert message["permissions"][0]["status"] == "rejected"
    assert chat_store.get_run(uid, run["id"])["message"]["permissions"][0]["status"] == "rejected"


def test_projection_recognizes_expiry_without_a_prior_draft_lookup(fresh_db):
    uid = quick_user()
    tid = thread(uid)
    card = draft(uid, tid)
    db.execute("UPDATE task_proposals SET created_at='2020-01-01T00:00:00Z' WHERE id=?", (card["id"],))
    with db.tx() as conn:
        skill_proposals.settle_cards(conn, uid, tid, [{"permissions": [card]}])
    assert card["status"] == "expired"
