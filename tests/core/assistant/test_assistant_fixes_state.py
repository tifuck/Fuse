"""Assistant edits, notification preferences and transient brief failures."""
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from app import assistant, assistant_brain, assistant_memory, chat_history, chat_tx, chats, cron, db, notices, push
from tests.core.assistant._brain import quiet_board  # noqa: F401
from tests.core.assistant._brain import set_settings
from tests.core.helpers import quick_user, run_async


def _seed(uid):
    tid = assistant.ensure_thread(uid)
    rows = chats.parse_messages([{"role": role, "content": f"{role} {i}"} for i in range(8)
                                 for role in ("user", "assistant")], strict=True)
    with chat_tx.transaction() as conn:
        conn.execute("UPDATE chat_threads SET messages=? WHERE id=?", (chat_tx.dumps(rows), tid))
        assistant_memory.settle(conn, uid, tid, rows, trim=False)
    return tid, rows


def _edit(uid, tid, before, after):
    with chat_tx.transaction() as conn:
        chat_tx.lock_thread(conn, tid, uid)
        assistant_memory.invalidate_edited(conn, uid, tid, before, after)
        conn.execute("UPDATE chat_threads SET messages=? WHERE id=?", (chat_tx.dumps(after), tid))
        return chat_history.build(conn, uid, tid, after, {})


@pytest.mark.parametrize("folded", [True, False])
def test_edit_corrects_recall_and_invalidates_only_affected_notes(adb, folded):
    uid = quick_user()
    tid, rows = _seed(uid)
    db.execute("INSERT INTO assistant_memory(thread_id,user_id,log,through_id,through_seq,version,updated_at) "
               "VALUES(?,?,?,?,6,1,?)", (tid, uid, "- Earlier note.", rows[5]["id"], db.now()))
    index = 2 if folded else 8
    after = [*rows[:index], {**rows[index], "content": "corrected"}]
    replay, info = _edit(uid, tid, rows, after)
    assert ("memory" in info) is not folded
    assert replay[-1]["content"] == "corrected"
    assert [row["text"] for row in assistant_memory.recall(uid)] == [row["content"] for row in after]


@pytest.mark.parametrize("save", ["edit", "resend"])
def test_editing_the_live_assistant_chat_discards_stale_folded_context(adb, save):
    from app import chat_store

    uid = quick_user()
    tid, rows = _seed(uid)
    db.execute("INSERT INTO assistant_memory(thread_id,user_id,log,through_id,through_seq,version,updated_at) "
               "VALUES(?,?,?,?,6,1,?)", (tid, uid, "- Obsolete note.", rows[5]["id"], db.now()))
    if save == "edit":
        chats.update_thread(uid, tid, messages=[*rows[:2], {**rows[2], "content": "new text"}])
    else:
        revision = chats.get_thread(uid, tid)["revision"]
        run = chat_store.start_turn(uid, tid, "new text", revision, None, model="offline", replace_from=2)["run"]
        chat_store.finish_run(run["id"], {"content": "ok"}, "completed")
    texts = [m["text"] for m in assistant_memory.recall(uid)]
    assert "new text" in texts and rows[2]["content"] not in texts
    assert not db.fetchone("SELECT log FROM assistant_memory WHERE thread_id=?", (tid,))["log"]


def test_an_edit_fences_the_first_in_flight_fold(adb, monkeypatch):
    uid = quick_user()
    tid, rows = _seed(uid)
    monkeypatch.setattr(assistant_memory, "TAIL_ROWS_HIGH", 10)
    monkeypatch.setattr(assistant_memory, "TAIL_ROWS_LOW", 4)
    writes = []

    async def write(system, text):
        writes.append(text)
        _edit(uid, tid, rows, [{**rows[0], "content": "correction"}, *rows[1:]])
        return "- 2026-12-01: Superseded text."

    assert run_async(assistant_memory.fold(uid, tid, write=write)) == 0
    assert len(writes) == 1
    assert not db.fetchone("SELECT log FROM assistant_memory WHERE thread_id=?", (tid,))["log"]


def test_push_preferences_do_not_create_a_profile_or_send_when_off(adb, monkeypatch):
    uid = quick_user()
    monkeypatch.setattr(push, "ready", lambda: True)
    monkeypatch.setattr(push, "subscriptions_for", lambda user_id: [{"id": "fake"}])
    send = AsyncMock(return_value=True)
    monkeypatch.setattr(push, "_send_bounded", send)
    assert run_async(push.notify_user(uid, {"title": "ready"})) == 1
    assert db.fetchone("SELECT 1 FROM assistant_profiles WHERE user_id=?", (uid,)) is None
    set_settings(uid, features={"push": False})
    assert run_async(push.notify_user(uid, {"status": "permission"})) == 0
    send.assert_awaited_once()


@pytest.mark.parametrize("start,end,hour,minute,allowed", [
    ("23:00", "07:00", 17, 30, False), ("23:00", "07:00", 0, 0, False),
    ("23:00", "07:00", 1, 30, True), ("10:00", "11:00", 5, 0, False),
    ("10:00", "10:00", 5, 0, True),
])
def test_quiet_hours_use_the_saved_zone_and_exclusive_end(adb, monkeypatch, start, end, hour, minute, allowed):
    uid = quick_user()
    set_settings(uid, quiet={"from": start, "to": end, "timezone": "Asia/Kolkata"})
    monkeypatch.setattr(cron, "utcnow", lambda: datetime(2026, 1, 1, hour, minute, tzinfo=timezone.utc))
    assert assistant.push_allowed(uid) is allowed


def test_quiet_hours_reject_an_invalid_zone(adb):
    with pytest.raises(assistant.AssistantError, match="timezone"):
        set_settings(quick_user(), quiet={"from": "23:00", "to": "07:00", "timezone": "Not/AZone"})


def test_a_failed_refresh_keeps_the_last_good_fingerprint_and_retries(adb, monkeypatch):
    uid = quick_user()
    assistant.profile(uid)
    write = AsyncMock(side_effect=["Old brief", "", "New brief"])
    monkeypatch.setattr(assistant_brain, "_write_brief", write)

    async def body():
        notices.post(uid, "one", title="First")
        await assistant_brain.brief(uid)
        await assistant_brain._brief_tasks[uid]
        old = await assistant_brain.brief(uid)
        notices.post(uid, "two", title="Second")
        await assistant_brain.brief(uid)
        await assistant_brain._brief_tasks[uid]
        assert await assistant_brain.brief(uid) == {**old, "pending": True}
        await assistant_brain._brief_tasks[uid]
        latest = await assistant_brain.brief(uid)
        assert latest["text"] == "New brief" and latest["fingerprint"] != old["fingerprint"]

    run_async(body())
