"""Passive badges and evidence-backed attention, without any model calls."""
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app import assistant, assistant_attention, chat_tx, db
from tests.core.assistant._brain import chat, project_chat, set_settings
from tests.core.helpers import quick_user


def _reply(uid, tid, *, days=3, content="Done.", tools=(), status="completed"):
    at = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rid = uuid4().hex
    db.execute(
        """INSERT INTO chat_runs (id,thread_id,user_id,status,request,message_id,message,created_at,updated_at,root_run_id)
           VALUES (?,?,?,?,'{}',?,?,?,?,?)""",
        (rid, tid, uid, status, uuid4().hex, json.dumps({"content": content, "tools": tools}), at, at, rid))
    db.execute("UPDATE chat_threads SET active_at=?,updated_at=?,revision=revision+1 WHERE id=?", (at, at, tid))
    return rid


def test_passive_entry_does_not_create_or_read_assistant_work(adb, monkeypatch):
    uid = quick_user()
    tid, public = chat(uid)
    rid = _reply(uid, tid, status="failed")
    monkeypatch.setattr(assistant_attention, "followups", lambda *args: pytest.fail("passive scan"))
    entry = assistant.entry(uid)
    assert entry["board"] == {"needs": [{"kind": "failed", "public_id": public, "ack": "failed:" + rid}], "moving": []}
    assert db.fetchone("SELECT 1 FROM assistant_profiles WHERE user_id=?", (uid,)) is None
    assert db.fetchone("SELECT 1 FROM chat_threads WHERE user_id=? AND kind='assistant'", (uid,)) is None
    assert assistant.profile(uid)["avatar"] == entry["profile"]["avatar"]
    assistant.acknowledge(uid, "failed:" + rid)
    assert not assistant.entry(uid)["board"]["needs"]


def test_emit_invalidates_without_a_snapshot(adb, monkeypatch):
    uid = quick_user()
    cursor = chat_tx.cursor(uid)
    monkeypatch.setattr(assistant, "board", lambda *args: pytest.fail("idle board read"))
    assistant_attention.emit(uid)
    [event] = chat_tx.events_after(uid, cursor)
    assert event["type"] == "assistant.board" and event["payload"] == {"invalidated": True}


def _todo(status):
    return {"name": "todo_write", "status": "done", "todos": [{"content": "Review logs", "status": status}]}


def test_followup_is_per_turn_and_can_be_deferred_or_dismissed(adb):
    uid = quick_user()
    tid, public = chat(uid)
    _reply(uid, tid, days=4, tools=[_todo("completed"), _todo("in_progress")])
    db.execute("UPDATE chat_threads SET unread=1 WHERE id=?", (tid,))
    [item] = assistant.board(uid)["needs"]
    assert item["public_id"] == public and item["kind"] == "followup" and "Review logs" in item["detail"]
    assert item["actions"] == ["open", "later", "dismiss"]
    assistant.acknowledge(uid, item["ack"], later=True)
    assert not assistant.board(uid)["needs"]
    assistant.acknowledge(uid, item["ack"], undo=True)
    assert assistant.board(uid)["needs"] == [item]
    assistant.acknowledge(uid, item["ack"])
    assert not assistant.board(uid)["needs"]
    _reply(uid, tid, content="**Next step:** Verify release notes.")
    [new] = assistant.board(uid)["needs"]
    assert new["ack"] != item["ack"] and "Verify release notes" in new["detail"]


def test_age_alone_settled_tasks_and_superseded_work_do_not_qualify(adb):
    uid = quick_user()
    for kw in ({}, {"tools": [_todo("pending"), _todo("cancelled")]}, {"content": "Next steps: None"},
               {"content": "Next step: verify", "days": 1}, {"content": "```\nNext step: an example\n```"}):
        _reply(uid, chat(uid)[0], **kw)
    tid, _ = chat(uid)
    _reply(uid, tid, days=4, tools=[_todo("pending")])
    _reply(uid, tid)
    assert assistant.board(uid)["needs"] == []


def test_only_readable_idle_chats_surface_partial_work(adb):
    uid = quick_user()
    project, tid, public = project_chat(uid)
    _reply(uid, tid, days=2, content="I couldn't verify the deployment.")
    set_settings(uid, level="read", projects={str(project): "see"})
    assert not assistant.board(uid)["needs"]
    set_settings(uid, level="off", projects={str(project): "read"})
    [item] = assistant.board(uid)["needs"]
    assert item["public_id"] == public and "verify" in item["detail"]
    db.execute("UPDATE chat_threads SET archived=1 WHERE id=?", (tid,))
    assert not assistant.board(uid)["needs"]


def test_involvement_filters_highlights_not_all_activity():
    ask = {"kind": "ask"}
    routine = {"kind": "question", "detail": "Use tabs or spaces?"}
    cost = {"kind": "question", "detail": "Pay $25 for the upgrade?"}
    followup = {"kind": "followup"}
    items = [ask, routine, cost, followup, {"kind": "unread"}]
    board = {"needs": list(items), "moving": [{"kind": "run"}]}
    assert assistant_attention.prioritize(board, {"involvement": "urgent"}) == {"needs": [ask], "moving": []}
    assert assistant_attention.prioritize(board, {}) == {"needs": [ask, cost, followup], "moving": []}
    assert assistant_attention.prioritize(board, {"involvement": "everything"}) == board
    assert board == {"needs": items, "moving": [{"kind": "run"}]}
