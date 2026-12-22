"""Passive badges and evidence-backed attention, without any model calls."""
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app import assistant, assistant_attention, chat_store, chat_tx, chats, db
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


def test_followup_survives_a_finish_across_two_seconds_but_not_an_edit(adb, monkeypatch):
    uid = quick_user()
    clock = [datetime.now(timezone.utc) - timedelta(days=3)]

    def now():
        clock[0] += timedelta(seconds=1)
        return clock[0].strftime("%Y-%m-%dT%H:%M:%SZ")

    monkeypatch.setattr(db, "now", now)

    def finished():
        tid, public = chat(uid)
        run = chat_store.start_turn(uid, public, "go", 0, None)["run"]
        chat_store.finish_run(run["id"], {"content": "Next step: Verify staging."}, "completed")
        ends = db.fetchone("SELECT r.updated_at AS run, t.updated_at AS thread FROM chat_runs r "
                           "JOIN chat_threads t ON t.id=r.thread_id WHERE r.id=?", (run["id"],))
        assert ends["run"] < ends["thread"]
        return tid, public, chats.get_thread(uid, tid)["messages"]

    _, kept, _ = finished()
    cut, _, rows = finished()
    chats.update_thread(uid, cut, messages=rows[:1])
    late, _, rows = finished()
    clock[0] += timedelta(minutes=5)
    chats.update_thread(uid, late, messages=[{**rows[0], "content": "changed"}, rows[1]])
    [item] = [i for i in assistant.board(uid)["needs"] if i["kind"] == "followup"]
    assert item["public_id"] == kept and "Verify staging" in item["detail"]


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


def test_search_matches_body_not_tool_output_and_respects_time_range(adb):
    uid = quick_user()
    settings = assistant.default_settings()
    _, target = chat(uid, "Staging", messages=[{"role": "user", "content": "Check duplicate checkout orders"},
                                              {"role": "assistant", "content": "Done."}])
    old, _ = chat(uid, "Staging checkout")
    _reply(uid, old, days=5)
    chat(uid, "Staging", messages=[{"role": "assistant", "content": "All good.",
                                   "tools": [{"name": "read_file", "status": "done", "output": "checkout"}]}])
    result = assistant_attention.search_chats(uid, settings, {"query": "staging CHECKOUT", "hours": 48})
    assert result["scanned"] == 2 and result["limited"] == 0
    [match] = result["matches"]
    assert match["chat"] == target and "duplicate checkout" in match["match"]
    assert match["latest"] == {"role": "assistant", "text": "Done."} and "unfinished" not in match
    for bad in ({"hours": False}, {"hours": 0}, {"project": "no"}, {"offset": -1}, {"query": []}, {"other": 1}):
        with pytest.raises(ValueError):
            assistant_attention.search_chats(uid, settings, bad)


def test_recent_search_respects_later_and_reports_incomplete_coverage(adb, monkeypatch):
    uid = quick_user()
    settings = assistant.default_settings()
    tid, _ = chat(uid, "Release", messages=[{"role": "user", "content": "Earlier discussion " * 100},
                                           {"role": "assistant", "content": "Next step: Verify staging."}])
    monkeypatch.setattr(assistant_attention, "_SEARCH_BYTES", 512)
    result = assistant_attention.search_chats(uid, settings, {"query": "staging"})
    assert result["limited"] == 1 and result["matches"][0]["unfinished"] == "Next step: Verify staging."
    assistant.acknowledge(uid, f"followup:{tid}@{result['matches'][0]['updated_at']}", later=True)
    [item] = assistant_attention.search_chats(uid, settings, {})["matches"]
    assert item["dismissed_or_deferred"] and "unfinished" not in item


def test_search_applies_ownership_and_reach_before_paging(adb, monkeypatch):
    uid = quick_user()
    other = quick_user("other@core.test")
    assistant.ensure_thread(uid)
    _, first = chat(uid, "one")
    _, second = chat(uid, "two")
    project, _, private = project_chat(uid)
    chat(other, "other user")
    monkeypatch.setattr(assistant_attention, "_SEARCH_PAGE", 1)
    settings = set_settings(uid, level="read", projects={str(project): "see"})
    a = assistant_attention.search_chats(uid, settings, {})
    b = assistant_attention.search_chats(uid, settings, {"offset": a["next_offset"]})
    assert [a["matches"][0]["chat"], b["matches"][0]["chat"]] == [second, first]
    assert b["next_offset"] is None
    assert not assistant_attention.search_chats(uid, settings, {"project": project})["matches"]
    settings = set_settings(uid, level="off", projects={str(project): "read"})
    result = assistant_attention.search_chats(uid, settings, {})
    assert result["matches"][0]["chat"] == private and result["next_offset"] is None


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
