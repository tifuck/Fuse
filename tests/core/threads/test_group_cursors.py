"""Cursor work and visibility for group-committed events."""
import asyncio
from unittest.mock import patch

from app import chat_events, chat_pub, chat_tx, chats, db, mysql_compat
from tests.core.helpers import quick_user, run_async

from ._support import events, pk


async def _publish(*items):
    chat_pub.start_publisher()
    try:
        loop = asyncio.get_running_loop()
        futures = [loop.create_future() for _ in items]
        for item, future in zip(items, futures):
            chat_pub.publish(*item, future=future)
        return await asyncio.gather(*futures)
    finally:
        await chat_pub.stop_publisher()


def test_each_live_group_locks_and_advances_its_cursor_once(fresh_db):
    alice, bob, idle = (quick_user(f"{name}@core.test") for name in ("alice", "bob", "idle"))
    real = mysql_compat.Conn.native
    calls = []

    def native(conn, sql, args=()):
        if "chat_event_cursors" in sql:
            calls.append("cursor")
        elif "chat_events" in sql:
            calls.append("event")
        return real(conn, sql, args)

    with patch.object(mysql_compat.Conn, "native", native):
        first, single, last, dropped = run_async(_publish(
            (alice, "test.a"), (bob, "test.b"), (alice, "test.c"), (idle, "test.d", None, {}, "missing-run")))

    assert calls == ["cursor", "event", "event", "cursor", "cursor", "event", "cursor"]
    assert first < last == chat_tx.cursor(alice)
    assert single == chat_tx.cursor(bob)
    assert dropped is None and chat_tx.committed_cursor(idle) is None


def test_group_keeps_floor_and_thread_watermarks_and_commits_before_callbacks(fresh_db):
    uid = quick_user()
    a, b = (pk(uid, chats.create_thread(uid, model="offline")["id"]) for _ in range(2))
    floor = chat_tx.cursor(uid)
    db.execute("UPDATE chat_event_cursors SET floor=? WHERE user_id=?", (floor, uid))
    seen = []

    with patch.object(chat_events, "notify", lambda users: seen.extend(chat_tx.cursor(user) for user in users)):
        first, middle, last, dropped = run_async(_publish(
            (uid, "notice.updated", a), (uid, "test.b", b), (uid, "test.a", a), (uid, "test.gone", b, {}, "missing-run")))

    assert dropped is None and seen == [last]
    assert [e["id"] for e in events(uid, floor)] == [first, middle, last]
    assert db.fetchone("SELECT floor FROM chat_event_cursors WHERE user_id=?", (uid,))[0] == floor
    assert chat_tx.committed_cursor(uid) == chat_tx.thread_event_watermark(uid, a) == last
    assert chat_tx.thread_event_watermark(uid, b) == middle
