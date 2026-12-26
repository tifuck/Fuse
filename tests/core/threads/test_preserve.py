"""Destructive cleanup must respect work that arrives after candidate selection."""
import hashlib
import json
from unittest.mock import patch

import pytest

from app import chat_drafts, chat_images, chat_queue, chat_store, chats, db, hosts, retention
from tests.core.features._support import make_host, make_project, make_schedule
from tests.core.helpers import quick_user

from ._support import events, image_attachment, image_url, pk
from .test_lock_order import _race
from .test_retention import NOW, PREFS, _chat, _project


def _background(uid, tid):
    db.execute("INSERT INTO command_jobs (id,user_id,host_id,thread_id,command,timeout_ms,status,background,created_at)"
               " VALUES ('job',?,1,?,'example',1000,'running',1,?)", (uid, tid, db.now()))


@pytest.mark.parametrize("archived_days", [None, 60])
@pytest.mark.parametrize("project", [False, True])
@pytest.mark.parametrize("change", ["pin", "schedule", "command", "edit"])
def test_old_chat_gaining_protection_after_the_snapshot_survives(fresh_db, project, change, archived_days):
    uid = quick_user()
    if project:
        pid = _project(uid, "old", idle_days=90, archived_days=archived_days)
    else:
        _chat(uid, "old", idle_days=90, archived_days=archived_days)
    activity = retention._thread_activity

    def snapshot(conn, user_id):
        threads, busy = activity(conn, user_id)
        tid = threads[0]["id"]
        if change == "pin":
            chats.update_thread(uid, tid, pinned=True)
        elif change == "schedule":
            db.execute("UPDATE chat_threads SET schedule_id=42 WHERE id=?", (tid,))
        elif change == "command":
            _background(uid, tid)
        else:
            chats.update_thread(uid, tid, title="mine")
        return threads, busy

    with patch.object(retention, "_thread_activity", snapshot):
        assert not any(retention.sweep_user(uid, PREFS, now=NOW).values())
    assert len(chats.list_threads(uid, archived=archived_days is not None)) == 1
    if project:
        assert db.fetchone("SELECT id FROM user_projects WHERE id=?", (pid,))


@pytest.mark.parametrize("mode", ["delete", "keep"])
def test_deleting_on_the_old_host_after_a_move_changes_no_session(fresh_db_fk, mode):
    uid = quick_user()
    old, new = make_host(uid), make_host(uid, "other")
    project = make_project(uid, old)
    thread = chats.create_thread(uid, model="offline", kind="project", host_id=old, project_id=project)
    result = _race(lambda: hosts.patch_project(uid, old, project, {"host_id": new}), (hosts, "projects_changed"),
                   lambda: hosts.delete_project(uid, old, project, sessions=mode),
                   waiting=lambda sql: "chat_threads" in sql and "FOR UPDATE" in sql)
    assert result is False
    kept = chats.get_thread(uid, thread["id"])
    assert (kept["project_id"], kept["host_id"]) == (project, new)
    assert hosts.get_project(uid, new, project) is not None


@pytest.mark.parametrize("adoption", ["pin", "draft", "queue", "background", "continued", "damaged follow-up"])
def test_schedule_trim_detaches_adopted_chats_without_losing_work(fresh_db_fk, adoption):
    uid = quick_user()
    sid = make_schedule(uid)["id"]
    thread = chats.create_thread(uid, model="offline", schedule_id=sid)
    token = thread["id"]
    tid = pk(uid, token)
    run = chat_store.start_turn(uid, tid, "scheduled", None, None, auto=True, scheduled=True, schedule_id=sid)["run"]
    chat_store.finish_run(run["id"], {"content": "done"}, "completed")
    if adoption == "pin":
        chats.update_thread(uid, token, pinned=True)
    elif adoption == "draft":
        chat_drafts.set_draft(uid, token, "typing")
    elif adoption == "queue":
        chat_queue.put(uid, tid, {"id": "queued", "text": "next"})
        chat_queue.hold(uid, tid)
    elif adoption == "background":
        _background(uid, tid)
    elif adoption == "damaged follow-up":
        rows = chats.get_thread(uid, token)["messages"]
        damaged = json.dumps([*rows, {"role": "user", "content": ["follow-up"]}])
        db.execute("UPDATE chat_threads SET messages=? WHERE id=?", (damaged, tid))
    else:
        followup = chat_store.start_turn(uid, tid, "follow-up", None, None)["run"]
        chat_store.finish_run(followup["id"], {"content": "answer"}, "completed")
    before = chats.get_thread(uid, token)
    cursor = chat_store.cursor(uid)
    with patch("app.command_jobs.cancel_thread") as cancel:
        assert chats.delete_schedule_owned_thread(uid, tid)
        cancel.assert_not_called()
    after = chats.get_thread(uid, token)
    assert after["schedule_id"] is None and after["revision"] == before["revision"] + 1
    assert after["messages"] == before["messages"] and chat_store.get_run(uid, run["id"])
    assert [e["type"] for e in events(uid, cursor)] == ["thread.updated"]
    if adoption == "damaged follow-up":
        assert db.fetchone("SELECT messages FROM chat_threads WHERE id=?", (tid,))["messages"] == damaged
    if adoption == "draft":
        assert chat_drafts.list_drafts(uid) == {token: "typing"}
    if adoption == "queue":
        assert db.fetchone("SELECT held FROM chat_queue WHERE thread_id=?", (tid,))["held"] == 1
    if adoption == "background":
        assert db.fetchone("SELECT status FROM command_jobs WHERE thread_id=?", (tid,))["status"] == "running"


def test_media_purge_strips_undelivered_steers_of_a_stopped_run(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    run = chat_store.start_turn(uid, thread["id"], "hello", None, None)["run"]
    chat_store.steer_turn(uid, thread["id"], "look", "steer", attachments=[image_attachment(1)])
    chat_store.finish_run(run["id"], {"content": "stopped"}, "cancelled")
    chats.update_thread(uid, thread["id"], archived=True)

    def pending():
        raw = db.fetchone("SELECT request FROM chat_runs WHERE id=?", (run["id"],))["request"]
        return json.loads(raw)["agent"]["pending_steers"][0]

    assert pending()["attachments"][0]["data"] == image_url(1)
    assert retention.purge_idle_media()["threads"] == 1
    assert pending()["text"] == "look"
    assert pending()["attachments"][0]["data"] == chat_images.ATTACHMENT_REMOVED


@pytest.mark.parametrize("kind", ["chat", "project", "schedule"])
def test_deletion_evicts_a_warm_attachment(fresh_db_fk, kind):
    uid = quick_user()
    if kind == "project":
        host = make_host(uid)
        project = make_project(uid, host)
        args = {"kind": "project", "host_id": host, "project_id": project}
    else:
        args = {"schedule_id": make_schedule(uid)["id"]} if kind == "schedule" else {}
    thread = chats.create_thread(uid, model="offline", **args)
    tid = pk(uid, thread["id"])
    data = image_url(3)
    sha = hashlib.sha256(data.encode()).hexdigest()
    if kind == "schedule":
        scheduled = chat_store.start_turn(uid, tid, "automatic", None, None, auto=True, scheduled=True,
                                          schedule_id=args["schedule_id"], attachments=[image_attachment(3)])["run"]
        chat_store.finish_run(scheduled["id"], {"content": "done"}, "completed")
    else:
        with db.tx() as conn:
            chat_images.save(conn, tid, uid, {sha: data})
    assert chat_images.attachment_image(uid, sha)
    if kind == "project":
        assert hosts.delete_project(uid, host, project)
    elif kind == "schedule":
        assert chats.delete_schedule_owned_thread(uid, tid)
    else:
        assert chats.delete_thread(uid, tid)
    assert (uid, sha) not in chat_images._cache
    assert chat_images.attachment_image(uid, sha) is None
