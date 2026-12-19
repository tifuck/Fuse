"""Assistant archive pagination, explicit reset, and bounded rolling memory."""
import pytest

from app import assistant, assistant_history, assistant_memory, chat_history, chat_store, chat_tx, chats, db
from tests.core.helpers import quick_user, run_async

from ._brain import quiet_board  # noqa: F401
from .test_memory import _exchanges, _remember, _seed, _thread


def test_archive_pages_by_display_id_not_timestamp_or_live_window(adb):
    uid = quick_user()
    tid = _thread(uid)
    rows = _seed(uid, tid, _exchanges(4))
    db.execute("UPDATE chat_threads SET messages=? WHERE id=?", (chat_tx.dumps(rows[6:]), tid))
    latest = assistant_history.page(uid, limit=2)
    assert latest["more"] and [m["id"] for m in latest["messages"]] == [r["id"] for r in rows[6:]]
    assert set(latest["messages"][0]) == {"id", "role", "content", "created_at"}
    older = assistant_history.page(uid, before=rows[6]["id"], limit=3)
    assert older["more"] and [m["content"] for m in older["messages"]] == [r["content"] for r in rows[3:6]]
    first = assistant_history.page(uid, before=older["messages"][0]["id"], limit=3)
    assert not first["more"] and [m["id"] for m in first["messages"]] == [r["id"] for r in rows[:3]]
    other = quick_user("other@core.test")
    _seed(other, _thread(other), _exchanges(1))
    with pytest.raises(assistant.AssistantError) as err:
        assistant_history.page(other, before=rows[6]["id"])
    assert err.value.status_code == 404


def test_cursor_can_be_an_unarchived_display_row(adb):
    uid = quick_user()
    rows = _exchanges(3)
    rows[2]["auto"] = True
    live = _seed(uid, _thread(uid), rows)
    earlier = assistant_history.page(uid, before=live[2]["id"])
    assert [m["id"] for m in earlier["messages"]] == [r["id"] for r in live[:2]]
    for invalid in (0, -1, 101, True, "bad"):
        with pytest.raises(assistant.AssistantError):
            assistant_history.page(uid, limit=invalid)


def test_clear_removes_only_own_archive_memory_and_runs(fresh_db_fk):
    uid, other = quick_user(), quick_user("other@core.test")
    tid = _thread(uid)
    _seed(other, _thread(other), _exchanges(1))
    rows = _seed(uid, tid, _exchanges(2))
    _remember(uid, tid, "- Earlier memory.", rows[1]["id"], 2)
    revision = chats.get_thread(uid, tid)["revision"]
    run = chat_store.start_turn(uid, tid, "pending", revision, None, model="offline")["run"]
    with pytest.raises(assistant.AssistantError) as err:
        assistant_history.clear(uid)
    assert err.value.status_code == 409 and len(assistant_history.page(uid)["messages"]) == 4
    chat_store.finish_run(run["id"], {"content": "done"}, "completed")
    assistant_history.clear(uid)
    assert not db.fetchone("SELECT 1 FROM chat_runs WHERE thread_id=?", (tid,))
    assert not db.fetchone("SELECT 1 FROM assistant_memory WHERE thread_id=?", (tid,))
    assert not assistant_memory.recall(uid)
    assert assistant_history.page(uid) == {"messages": [], "more": False}
    assert assistant.ensure_thread(uid) != tid
    assert len(assistant_history.page(other)["messages"]) == 2


def test_delayed_fold_cannot_exhaust_the_live_window(adb, monkeypatch):
    monkeypatch.setattr(assistant_memory, "TRIM_AT", 10)
    monkeypatch.setattr(assistant_memory, "TRIM_TO", 6)
    uid = quick_user()
    tid = _thread(uid)
    rows = _seed(uid, tid, _exchanges(7))
    with chat_tx.transaction() as conn:
        keep, cut, _ = assistant_memory.settle(conn, uid, tid, rows, trim=True)
        replay, _ = chat_history.build(conn, uid, tid, keep, {})
    assert cut == 8 and keep == rows[8:]
    assert "question 3" in replay[0]["content"] and replay[2]["content"] == "question 4"
    assert len(assistant_history.page(uid)["messages"]) == len(rows)


def test_edit_of_folded_message_after_trim_preserves_older_archive(adb):
    uid = quick_user()
    tid = _thread(uid)
    rows = _seed(uid, tid, _exchanges(6))
    _remember(uid, tid, "- Obsolete note.", rows[7]["id"], 8)
    db.execute("UPDATE chat_threads SET messages=? WHERE id=?", (chat_tx.dumps(rows[4:]), tid))
    with pytest.raises(chats.ChatValidationError):
        chats.update_thread(uid, tid, messages=[{**rows[0], "content": "overwrite"}])
    chats.update_thread(uid, tid, messages=[{**rows[4], "content": "edited"}])
    archived = assistant_history.page(uid)["messages"]
    assert [m["content"] for m in archived] == [r["content"] for r in rows[:4]] + ["edited"]
    saved = db.fetchone("SELECT log FROM assistant_memory WHERE thread_id=?", (tid,))
    assert "question 1" in saved["log"] and "Obsolete" not in saved["log"]


def test_window_tracks_model_budget_and_fold_keeps_action_receipts(adb):
    uid = quick_user()
    tid = _thread(uid)
    rows = _exchanges(10)
    for row in rows:
        row["content"] += "x" * 6000
    rows[1]["tools"] = [{"name": "start_chat", "status": "done", "id": "call",
                         "preview": "Started a new chat [demo].", "output": "not a receipt"}]
    db.execute("UPDATE chat_threads SET compaction=? WHERE id=?", ('{"window_override":256000}', tid))
    _seed(uid, tid, rows)
    calls = []

    async def write(system, text):
        calls.append(text)
        return "- A note."

    assert run_async(assistant_memory.fold(uid, tid, write=write)) == 0
    db.execute("UPDATE chat_threads SET compaction=? WHERE id=?", ('{"window_override":32000}', tid))
    assert run_async(assistant_memory.fold(uid, tid, write=write)) > 0
    assert "Started a new chat [demo]." in calls[0] and "not a receipt" not in calls[0]
    saved = db.fetchone("SELECT log FROM assistant_memory WHERE thread_id=?", (tid,))
    assert "Started a new chat [demo]." in saved["log"]
