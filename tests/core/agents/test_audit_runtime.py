"""Subagent handoff across deferred finishes and new legs."""
from unittest.mock import patch

import pytest

from app import chat_runs, chat_store, chats
from tests.core.helpers import run_async

from ._support import child, coding_user, parent_and_thread, set_running


@pytest.mark.parametrize("status", ["completed", "failed"])
def test_a_parked_child_finish_settles_followups(fresh_db, status):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    worker = child(uid, thread, parent, background=True)
    ident = worker["id"]
    set_running(ident)
    assert chat_store.queue_followup(ident, "inspect the lexer too")
    with patch.object(chat_store, "finish_run", side_effect=OSError("connection lost")), \
            patch.object(chat_runs, "_FINISH_BACKOFF", (0,)):
        assert not run_async(chat_runs._finish_durably(ident, {"content": "REPORT"}, status))
    with patch.object(chat_runs, "schedule_wake"):
        chat_runs.reap_orphans(uid)
    current = chat_store.get_run(uid, ident)
    assert not current["request"]["agent"]["pending_followups"]
    if status == "completed":
        assert current["status"] == "queued"
        assert "inspect the lexer too" in current["request"]["messages"][-1]["content"]
    else:
        assert current["status"] == "failed"
        assert "inspect the lexer too" in chat_store.child_writeup(current)


def test_a_message_after_delivery_does_not_repeat_any_earlier_report(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    ident = child(uid, thread, parent, background=True)["id"]
    chat_store.finish_run(ident, {"content": "ONE"}, "completed")
    chat_store.message_child(uid, ident, "more")
    chat_store.finish_run(ident, {"content": "TWO"}, "completed")
    assert "ONE" in chat_store.child_writeup(chat_store.get_run(uid, ident))
    chat_store.mark_wake_sent([ident])
    chat_store.message_child(uid, ident, "new work")
    chat_store.finish_run(ident, {"content": "THREE"}, "completed")
    assert chat_store.child_writeup(chat_store.get_run(uid, ident)) == "THREE"


def test_stop_reaches_reopened_descendant_after_its_parent_moved(fresh_db):
    uid = coding_user(nested=True)
    thread, first = parent_and_thread(uid)
    lead = child(uid, thread, first, allow_nested_spawn=True)
    nested = child(uid, thread, lead, allow_nested_spawn=True)
    leaf = child(uid, thread, nested, allow_nested_spawn=True)
    for run in (leaf, nested, lead):
        chat_store.finish_run(run["id"], {"content": "done"}, "completed")
    chat_store.finish_run(first["id"], {"content": "done", "tools": [
        {"id": "a", "name": "spawn_subagent", "child_id": lead["id"], "status": "done"}]}, "completed")
    view = chats.get_thread(uid, thread["id"])
    second = chat_store.start_turn(uid, thread["id"], "again", view["revision"], None)["run"]
    child(uid, thread, second, resume_from_id=nested["id"], allow_nested_spawn=True)
    chat_store.message_child(uid, leaf["id"], "one last check")
    current = chat_store.get_run(uid, leaf["id"])
    assert current["root_run_id"] == current["request"]["agent"]["root_run_id"] == second["id"]
    assert current["agent_depth"] == current["request"]["agent"]["depth"] == 2
    chat_store.request_cancel_self(uid, nested["id"], by_user=True)
    assert chat_store.get_run(uid, leaf["id"])["cancel_requested"]
