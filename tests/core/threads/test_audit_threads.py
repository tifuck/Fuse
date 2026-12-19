"""Cross-transaction checks for session binding, forks and synchronized metadata."""
import json

import pytest

from app import chat_drafts, chat_store, chats, command_jobs, db, hosts
from tests.core.features._support import make_host, make_project
from tests.core.helpers import quick_user

from ._support import events, pk, runs_of
from .test_lock_order import _race
from .test_queue_safety import _stopped_steer


@pytest.mark.parametrize("create", [True, False])
def test_a_session_cannot_join_a_project_that_just_moved(fresh_db_fk, create):
    uid = quick_user()
    old, new = make_host(uid), make_host(uid, "second")
    project = make_project(uid, old)
    chat = chats.create_thread(uid, model="offline")

    def join():
        with pytest.raises(chats.ChatValidationError) as refused:
            if create:
                chats.create_thread(uid, kind="project", host_id=old, project_id=project, command_id="new-session")
            else:
                chats.move_thread_to_project(uid, chat["id"], old, project, expected_revision=chat["revision"])
        assert refused.value.status_code == 404

    # The command has its snapshot, but hasn't locked the target project yet.
    _race(join, (chat_store, "check_revision"), lambda: hosts.patch_project(uid, old, project, {"host_id": new}),
          after=True, waiting=lambda _: False)
    assert [(t["host_id"], t["project_id"]) for t in chats.list_threads(uid)] == [(None, None)]


def test_admission_refuses_a_stale_project_machine_binding(fresh_db_fk):
    uid = quick_user()
    old, new = make_host(uid), make_host(uid, "second")
    project = make_project(uid, old)
    session = chats.create_thread(uid, model="offline", kind="project", host_id=old, project_id=project)
    db.execute("UPDATE user_projects SET host_id=? WHERE id=?", (new, project))
    with pytest.raises(chats.ChatValidationError, match="binding changed"):
        chat_store.start_turn(uid, session["id"], "run", None, None)
    assert not runs_of(uid, session["id"])


def test_project_move_rechecks_sessions_added_after_its_snapshot(fresh_db_fk):
    uid = quick_user()
    old, new = make_host(uid), make_host(uid, "second")
    project = make_project(uid, old)

    def move():
        with pytest.raises(hosts.HostError) as refused:
            hosts.patch_project(uid, old, project, {"host_id": new})
        assert refused.value.status_code == 409

    _race(move, (hosts, "_lock_project_sessions"),
          lambda: chats.create_thread(uid, kind="project", host_id=old, project_id=project),
          after=True, waiting=lambda _: False)
    assert hosts.get_project(uid, old, project) is not None
    assert chats.list_threads(uid)[0]["host_id"] == old


def test_project_draft_moves_with_its_session_key_and_announces_both_keys(fresh_db_fk):
    uid = quick_user()
    old, new = make_host(uid), make_host(uid, "second")
    project = make_project(uid, old)
    before, after = f"p:{old}:{project}", f"p:{new}:{project}"
    chat_drafts.set_draft(uid, before, "unsent")
    cursor = chat_store.cursor(uid)
    hosts.patch_project(uid, old, project, {"host_id": new})
    assert chat_drafts.list_drafts(uid) == {after: "unsent"}
    changes = events(uid, cursor)
    assert [e["type"] for e in changes] == ["projects.updated", "draft.updated", "draft.updated"]
    assert [(e["payload"]["key"], e["payload"]["text"]) for e in changes[1:]] == [(before, ""), (after, "unsent")]
    chat_drafts.set_draft(uid, before, "last keystroke")
    assert chat_drafts.list_drafts(uid) == {after: "last keystroke"}


def test_project_move_preserves_a_draft_stranded_on_the_destination(fresh_db):
    uid = quick_user()
    old, new = make_host(uid), make_host(uid, "second")
    project = make_project(uid, old)
    target = f"p:{new}:{project}"
    db.execute("INSERT INTO chat_drafts(user_id,draft_key,text,updated_at) VALUES(?,?,?,?)",
               (uid, target, "previous draft", db.now()))
    chat_drafts.set_draft(uid, f"p:{old}:{project}", "current draft")
    hosts.patch_project(uid, old, project, {"host_id": new})
    drafts = chat_drafts.list_drafts(uid)
    assert drafts.pop(target) == "current draft"
    [(key, text)] = drafts.items()
    assert key.startswith("stash:") and text == "previous draft"


@pytest.mark.parametrize("delete_host", [True, False])
def test_project_deletion_clears_only_its_own_draft(fresh_db_fk, delete_host):
    uid = quick_user()
    host, other = make_host(uid), make_host(uid, "second")
    project = make_project(uid, host)
    gone, kept = f"p:{host}:{project}", f"p:{other}:{make_project(uid, other)}"
    chat_drafts.set_draft(uid, gone, "gone")
    chat_drafts.set_draft(uid, kept, "keep")
    if delete_host:
        hosts.delete_host(uid, host)
    else:
        hosts.delete_project(uid, host, project)
    chat_drafts.set_draft(uid, gone, "late save")
    assert chat_drafts.list_drafts(uid) == {kept: "keep"}


def test_labels_and_list_keep_the_memory_switch(fresh_db):
    uid = quick_user()
    chat = chats.create_thread(uid, model="offline")
    cursor = chat_store.cursor(uid)
    chats.update_thread(uid, chat["id"], memory_off=True)
    chats.update_thread(uid, chat["id"], title="Renamed")
    assert chats.list_threads(uid)[0]["memory_off"] is True
    labels = [e["payload"] for e in events(uid, cursor) if e["type"] == "thread.updated"]
    assert [e["memory_off"] for e in labels if e["labels_only"]] == [True, True]


def test_fork_racing_finalization_does_not_keep_a_placeholder(fresh_db):
    uid = quick_user()
    chat = chats.create_thread(uid, model="offline")
    run = chat_store.start_turn(uid, chat["id"], "question", chat["revision"], None)["run"]
    revision = chats.get_thread(uid, chat["id"])["revision"]

    def fork():
        with pytest.raises(chats.ChatValidationError) as conflict:
            chats.fork_thread(uid, chat["id"], expected_revision=revision)
        assert conflict.value.status_code == 409

    _race(fork, (chat_store, "check_revision"), lambda: chat_store.finish_run(run["id"], {"content": "done"}, "completed"),
          after=True, waiting=lambda _: False)
    assert len(chats.list_threads(uid)) == 1
    assert chats.fork_thread(uid, chat["id"])["messages"][-1]["content"] == "done"


def test_fork_does_not_redeliver_a_pending_command_result(fresh_db):
    uid = quick_user()
    chat = chats.create_thread(uid, model="offline")
    tid = pk(uid, chat["id"])
    run = chat_store.start_turn(uid, tid, "work", chat["revision"], None)["run"]
    chat_store.finish_run(run["id"], {"content": "done"}, "completed")
    db.execute("INSERT INTO command_jobs(id,user_id,thread_id,run_id,host_id,command,timeout_ms,status,notify,created_at)"
               " VALUES('123456abcdef',?,?,?,0,'example',1000,'completed',1,?)", (uid, tid, run["id"], db.now()))
    fork = chats.fork_thread(uid, tid)
    copied = pk(uid, fork["id"])
    assert db.fetchone("SELECT id FROM command_jobs WHERE thread_id=?", (copied,))["id"] != "123456abcdef"
    assert {r["thread_id"] for r in command_jobs.pending_wake_threads() if r["user_id"] == uid} == {tid}
    assert command_jobs.pending_envelopes(uid, copied) == []


def test_a_fork_of_an_interrupted_turn_can_continue_its_own_history(fresh_db):
    uid = quick_user()
    chat = chats.create_thread(uid, model="offline")
    run = chat_store.start_turn(uid, chat["id"], "start", chat["revision"], None)["run"]
    chat_store.save_turn_progress(run["id"], run["request"]["messages"])
    chat_store.finish_run(run["id"], {"content": "partial"}, "interrupted")
    fork = chats.fork_thread(uid, chat["id"])
    [copy] = runs_of(uid, fork["id"])
    assert chat_store.resume_run(uid, copy["id"])["status"] == "queued"
    assert chat_store.get_run(uid, run["id"])["status"] == "interrupted"


def test_forked_stopped_steer_resumes_under_new_ids(fresh_db):
    uid = quick_user()
    thread, original = _stopped_steer(uid)
    fork = chats.fork_thread(uid, thread)
    [copy] = runs_of(uid, fork["id"], "id, request, provider_messages")
    part = json.loads(copy["request"])["agent"]["display_parts"][0]
    assert part["steer_id"] != "steer-1"
    assert f"(steer:{part['steer_id']})" in copy["provider_messages"]
    assert chat_store.resume_run(uid, copy["id"])["status"] == "queued"
    assert chat_store.get_run(uid, original)["status"] == "cancelled"


@pytest.mark.parametrize("index", [0, 2])
def test_fork_does_not_turn_an_edited_prompt_or_steer_into_a_resumable_turn(fresh_db, index):
    uid = quick_user()
    thread, _ = _stopped_steer(uid)
    rows = [{k: m[k] for k in ("id", "role", "content")} for m in chats.get_thread(uid, thread)["messages"]]
    rows[index]["content"] = "edited"
    chats.update_thread(uid, thread, messages=rows)
    fork = chats.fork_thread(uid, thread)
    [copy] = runs_of(uid, fork["id"])
    with pytest.raises(chats.ChatValidationError, match="edited"):
        chat_store.resume_run(uid, copy["id"])
