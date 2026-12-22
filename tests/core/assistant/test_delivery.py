"""Returns are projections of durable claims, never the last activity of a chat."""
import json
from uuid import uuid4

import pytest

from app import assistant, assistant_delivery as delivery, chat_checkpoint, chat_children, chat_queue
from app import chat_recovery, chat_run_state as runs, chats, db, secret_guard
from tests.core.features._support import make_host, make_project
from tests.core.helpers import quick_user

READ = {"level": "read"}


@pytest.fixture
def chat(adb):
    uid = quick_user()
    assistant.ensure_thread(uid)
    view = chats.create_thread(uid, model="offline", tools=[])
    return uid, chats.resolve_thread_pk(uid, view["id"]), view["id"]


def _claim(uid, **fields):
    ident = fields.pop("id", "ap_" + uuid4().hex)
    meta = {"assistant_thread": assistant.ensure_thread(uid), "delivery": "await", "at": db.now(),
            "title": "private objective", **fields}
    db.execute("INSERT INTO chat_commands(user_id,command_id,fingerprint,result) VALUES(?,?,?,?)",
               (uid, "assistant-action:" + ident, ident, json.dumps({"pending": True, "delegation": meta})))
    return ident


def _queue(uid, tid, ident, monkeypatch, **kwargs):
    """The assistant's own put; its admission rules are test_destination's."""
    monkeypatch.setattr("app.assistant_actions.admit_queued", lambda *args: None)
    chat_queue.put(uid, tid, {"id": "as-" + ident, "text": "work", "_assistant": True}, **kwargs)


def _start(uid, tid, ident=None, **kwargs):
    command = chat_queue.command_id("as-" + ident) if ident else None
    return runs.start_turn(uid, tid, "work", None, command, **kwargs)["run"]["id"]


def _card(uid):
    item, = delivery.items(uid, READ)
    return item


def test_queue_hold_release_and_cancel_never_fall_through_to_the_active_run(chat, monkeypatch):
    uid, tid, public = chat
    _start(uid, tid)
    ident = _claim(uid)
    _queue(uid, tid, ident, monkeypatch)
    assert _card(uid)["status"] == "queued" and _card(uid)["chat"] == public
    chat_queue.hold(uid, tid)
    assert _card(uid)["status"] == "held"
    _queue(uid, tid, ident, monkeypatch, release=True)
    assert _card(uid)["status"] == "queued"
    chat_queue.delete(uid, tid, "as-" + ident)
    assert _card(uid)["status"] == "cancelled" and "run_id" not in _card(uid)


def test_exact_turn_wins_over_queue_row_and_later_unrelated_turn(chat, monkeypatch):
    uid, tid, public = chat
    ident = _claim(uid, id=uuid4().hex, delivery="background")
    _queue(uid, tid, ident, monkeypatch)
    run = _start(uid, tid, ident)
    assert _card(uid)["run_id"] == run
    runs.finish_run(run, {"content": "first"}, "completed")
    runs.finish_run(_start(uid, tid), {"content": "unrelated"}, "completed")
    card = _card(uid)
    assert (card["id"], card["chat"], card["run_id"], card["result"]) == (ident, public, run, "first")
    db.execute("UPDATE chat_threads SET messages='[]' WHERE id=?", (tid,))
    assert _card(uid)["status"] == "unavailable" and "result" not in _card(uid)


def test_steer_returns_only_the_continuation(chat):
    uid, tid, _ = chat
    run = _start(uid, tid)
    chat_checkpoint.checkpoint(run, {"content": "before"}, [])
    command = chat_queue.command_id("as-" + _claim(uid))
    runs.steer_turn(uid, tid, "also this", command)
    assert _card(uid)["run_id"] == run
    chat_checkpoint.save_turn_progress(run, [{"role": "user", "content": chat_children.steer_envelope(command, "also this")}])
    chat_children.seal_steer_display(run, [command])
    runs.finish_run(run, {"content": "beforeafter"}, "completed")
    assert _card(uid)["result"] == "after"


def test_undelivered_steer_does_not_return_pre_steer_output(chat):
    uid, tid, _ = chat
    run = _start(uid, tid)
    runs.steer_turn(uid, tid, "again", chat_queue.command_id("as-" + _claim(uid)))
    for _ in range(4):
        runs.finish_run(run, {"content": "before"}, "completed")
    assert _card(uid)["status"] == "interrupted" and "result" not in _card(uid)


def test_follow_and_schedule_bind_directly_but_detached_only_links(chat):
    uid, tid, public = chat
    run = _start(uid, tid)
    follow = _claim(uid, run_id=run)
    detached = _claim(uid, run_id=run, delivery="detached")
    runs.finish_run(run, {"content": "reply"}, "completed")
    link, result = delivery.items(uid, READ)
    assert link["id"] == detached and link["chat"] == public and not {"run_id", "result", "detail"} & link.keys()
    assert (result["id"], result["run_id"], result["result"]) == (follow, run, "reply")
    base = {"id": "watch", "delivery": "background", "schedule": "s1", "title": "watch", "enabled": True}
    assert delivery.run_item(uid, READ, run, base) == {**base, "chat": public, "run_id": run,
                                                     "status": "completed", "result": "reply"}


def test_no_title_or_result_across_project_user_and_assistant_boundaries(chat):
    uid, tid, _ = chat
    run = _start(uid, tid, _claim(uid))
    runs.finish_run(run, {"content": "private result"}, "completed")
    host = make_host(uid)
    project = make_project(uid, host)
    db.execute("UPDATE chat_threads SET kind='project',project_id=?,host_id=? WHERE id=?", (project, host, tid))
    assert _card(uid)["result"] == "private result"
    restricted, = delivery.items(uid, {"level": "act", "projects": {str(project): "see"}})
    other = quick_user("other@core.test")
    _claim(other, run_id=run)
    for card in (restricted, _card(other)):
        assert card["status"] == "unavailable" and "private" not in json.dumps(card)
        assert not {"chat", "result", "run_id"} & card.keys()
    chats.delete_thread(uid, assistant.ensure_thread(uid))
    assistant.ensure_thread(uid)
    assert delivery.items(uid, READ) == []


def test_only_bounded_redacted_final_text_returns(chat):
    uid, tid, _ = chat
    value = "SyntheticPassphrase48"
    secret_guard.add_manual(uid, "TEST_LABEL", value, env=True)
    run = _start(uid, tid, _claim(uid, title=value))
    text = f"Done. {value} password=unregistered " + "more " * 1000
    runs.finish_run(run, {"content": "checking" + text, "segments": [
        {"type": "content", "text": "checking"}, {"type": "delivery", "text": "untrusted"},
        {"type": "content", "text": text}]}, "completed")
    card = _card(uid)
    assert card["result"].startswith("Done.") and len(card["result"]) == 4000
    assert not any(word in json.dumps(card) for word in (value, "unregistered", "untrusted", "checking"))


@pytest.mark.parametrize("status", ["failed", "interrupted", "cancelled"])
def test_unsuccessful_run_never_returns_partial_text(chat, status):
    uid, tid, _ = chat
    run = _start(uid, tid, _claim(uid))
    runs.finish_run(run, {"content": "partial"}, status)
    assert _card(uid)["status"] == status and "result" not in _card(uid)


def test_stop_and_resume_keep_the_same_run_binding(chat):
    uid, tid, _ = chat
    run = _start(uid, tid, _claim(uid))
    chat_checkpoint.save_turn_progress(run, [{"role": "user", "content": "work"}])
    runs.request_cancel(uid, run)
    assert _card(uid)["status"] == "cancelled"
    runs.finish_run(run, {"content": "partial"}, "completed")
    assert "result" not in _card(uid)
    chat_recovery.resume_run(uid, run)
    assert _card(uid)["status"] == "queued"
    runs.finish_run(run, {"content": "finished"}, "completed")
    assert _card(uid)["result"] == "finished"
    runs.request_cancel(uid, run)
    assert _card(uid)["status"] == "cancelled" and "result" not in _card(uid)


def test_pending_child_then_causal_wake_but_not_an_unrelated_turn(chat):
    uid, tid, _ = chat
    root = _start(uid, tid, _claim(uid))
    child = uuid4().hex
    db.execute("""INSERT INTO chat_runs (id,user_id,thread_id,status,parent_run_id,root_run_id,agent_depth,
                  request,message_id,message,created_at,updated_at) VALUES(?,?,?,'running',?,?,1,?,?,'{}',?,?)""",
               (child, uid, tid, root, root, json.dumps({"agent": {"background": True}}), uuid4().hex, db.now(), db.now()))
    runs.finish_run(root, {"content": "started"}, "completed")
    assert _card(uid)["status"] == "waiting"
    db.execute("UPDATE chat_runs SET status='completed' WHERE id=?", (child,))
    assert _card(uid)["status"] == "waiting" and "result" not in _card(uid)
    wake = runs.start_turn(uid, tid, "report", None, "wake-child", auto=True, wake=([child], {child: "report"}))["run"]
    runs.mark_wake_sent([child])
    assert _card(uid)["run_id"] == wake["id"] and "result" not in _card(uid)
    runs.finish_run(wake["id"], {"content": "final"}, "completed")
    runs.finish_run(_start(uid, tid), {"content": "other"}, "completed")
    assert _card(uid)["result"] == "final"


def test_unconsumed_command_and_failed_command_wake(chat):
    uid, tid, _ = chat
    root = _start(uid, tid, _claim(uid))
    job = uuid4().hex
    db.execute("""INSERT INTO command_jobs(id,user_id,host_id,thread_id,run_id,command,timeout_ms,background,
                  notify,status,created_at) VALUES(?,?,?,?,?,'fixture',1000,1,1,'completed',?)""",
               (job, uid, make_host(uid), tid, root, db.now()))
    runs.finish_run(root, {"content": "started"}, "completed")
    assert _card(uid)["status"] == "waiting"
    wake = runs.start_turn(uid, tid, "report", None, "wake-job", auto=True, wake=([], {}), command_receipt_ids=[job])["run"]
    runs.finish_run(wake["id"], {"content": "partial"}, "failed")
    assert _card(uid)["status"] == "failed" and "result" not in _card(uid)
