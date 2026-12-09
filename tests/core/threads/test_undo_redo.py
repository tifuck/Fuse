"""Undo and Redo replace the transcript with a snapshot the page holds. Rows
an Undo removed lose their run once the next turn starts
(purge_orphan_subagents), so a Redo must land from what the page sends back:
permission cards and automatic turns included."""
import pytest

from app import chat_store, chats, db
from app.chat_schema import CONTENT_MAX
from app.chats import ChatValidationError
from tests.core.helpers import quick_user

from ._support import pk

PAGE_KEYS = {"id", "role", "content", "reasoning", "error", "usage", "tools", "notice", "segments",
             "elapsedMs", "endedAt", "model", "stopped", "auto", "attachments"}


def _page(uid, thread_id):
    """The transcript as the page saves it: never with permission records."""
    thread = chats.get_thread(uid, thread_id)
    return thread["revision"], [{k: v for k, v in msg.items() if k in PAGE_KEYS} for msg in thread["messages"]]


def _turn(uid, thread_id, text, reply, **turn):
    thread = chats.get_thread(uid, thread_id)
    run = chat_store.start_turn(uid, thread_id, text, thread["revision"], None, **turn)["run"]
    chat_store.finish_run(run["id"], reply, "completed")
    return run


def _undo_redo(uid, thread_id):
    revision, rows = _page(uid, thread_id)
    undone = chats.update_thread(uid, thread_id, messages=rows[:-2], expected_revision=revision)
    return chats.update_thread(uid, thread_id, messages=rows, expected_revision=undone["revision"])


def test_redo_brings_back_a_reply_with_its_permission_card(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    perm = {"id": "ask-1", "kind": "tool_permission", "status": "allowed", "tool": "run_terminal_command", "host": "box", "command": "ls"}
    _turn(uid, thread["id"], "list it", {"content": "done", "permissions": [perm],
                                         "segments": [{"type": "permission", "id": "ask-1"}, {"type": "content", "text": "done"}]})

    redone = _undo_redo(uid, thread["id"])

    assert [m["content"] for m in redone["messages"]] == ["list it", "done"]
    assert redone["messages"][1]["segments"] == [{"type": "permission", "id": "ask-1"}, {"type": "content", "text": "done"}]


def test_redo_brings_back_a_long_automatic_turn_but_not_a_forged_one(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    _turn(uid, thread["id"], "start", {"content": "ok"})
    report = "r" * (CONTENT_MAX + 10)
    _turn(uid, thread["id"], report, {"content": "noted"}, auto=True)

    redone = _undo_redo(uid, thread["id"])

    assert redone["messages"][2]["auto"] is True and redone["messages"][2]["content"] == report
    revision, rows = _page(uid, thread["id"])
    undone = chats.update_thread(uid, thread["id"], messages=rows[:-2], expected_revision=revision)
    rows[2]["content"] = "y" * (CONTENT_MAX + 10)
    with pytest.raises(ChatValidationError, match="content"):
        chats.update_thread(uid, thread["id"], messages=rows, expected_revision=undone["revision"])


def test_a_background_subagent_still_running_does_not_block_undo(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    root = _turn(uid, thread["id"], "spawn", {"content": "spawned"})
    db.execute("INSERT INTO chat_runs (id, user_id, thread_id, parent_run_id, message_id, status, request, message, created_at, updated_at) "
               "VALUES (?,?,?,?,?,?,?,?,?,?)",
               ("child-1", uid, pk(uid, thread["id"]), root["id"], "child-msg", "running", "{}", "{}", db.now(), db.now()))
    revision, _ = _page(uid, thread["id"])

    cleared = chats.update_thread(uid, thread["id"], messages=[], expected_revision=revision)

    assert cleared["messages"] == []
    assert db.fetchone("SELECT status FROM chat_runs WHERE id='child-1'")["status"] == "running"


def test_a_queued_or_running_root_turn_still_blocks_undo(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    chat_store.start_turn(uid, thread["id"], "working", thread["revision"], None)
    revision, _ = _page(uid, thread["id"])

    with pytest.raises(ChatValidationError, match="active run"):
        chats.update_thread(uid, thread["id"], messages=[], expected_revision=revision)
