"""Queue reads fetch only missing bodies; writes share the thread's byte limit."""
from unittest.mock import patch

import pytest

from app import chat_queue, chats, db, mysql_compat
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import make_user, quick_user

from ._support import pk
from .test_lock_order import _race
from .test_queue import _busy_thread


def _used(tid):
    return db.fetchone("SELECT SUM(OCTET_LENGTH(body)) FROM chat_queue WHERE thread_id=?", (tid,))[0]


def test_sync_reads_only_missing_user_bodies_in_one_batch(fresh_db, monkeypatch):
    uid = quick_user()
    tid = pk(uid, chats.create_thread(uid, model="offline")["id"])
    monkeypatch.setattr("app.assistant_actions.admit_queued", lambda *args: None)
    chat_queue.put(uid, tid, {"id": "as-hidden", "text": "handoff", "_assistant": True})
    for i in range(3):
        chat_queue.put(uid, tid, {"id": f"q{i}", "text": str(i), "priority": i})
    reads = []
    real = mysql_compat.Conn.native

    def native(conn, sql, args=()):
        result = real(conn, sql, args)
        if "FROM `chat_queue`" in sql and "`body`" in sql:
            reads.append(result.rowcount)
        return result

    with patch.object(mysql_compat.Conn, "native", native):
        items = chat_queue.items(uid, tid, have={"q1", "unknown"})
        assert reads == [2]
        assert [item["id"] for item in items] == ["q2", "q1", "q0"]
        assert [item.get("text") for item in items] == ["2", None, "0"]
        reads.clear()
        known = chat_queue.items(uid, tid, have={item["id"] for item in items})
        assert reads == []
        assert known == [{k: v for k, v in item.items() if k not in ("text", "attachments")} for item in items]


def test_http_queue_counts_held_attachments_and_preserves_receipts(fresh_db, monkeypatch):
    uid = make_user()
    thread, _ = _busy_thread(uid)
    tid = pk(uid, thread["id"])
    url = f"/chat/threads/{thread['id']}/queue"
    item = {"id": "a", "attachments": [{"id": "f", "kind": "text", "data": "文" * 1000}]}
    with web_client() as web:
        sign_in(web, uid)
        assert web.post(url, json=item).status_code == 200
        chat_queue.hold(uid, tid)
        monkeypatch.setattr(chat_queue, "PER_THREAD_BYTES", _used(tid) + 1)
        assert web.post(url, json={"id": "b", "text": "next"}).status_code == 413
        assert web.get(url + "?have=a").json()["items"] == [{"id": "a", "priority": 0, "created": 0, "held": True}]
        assert web.delete(url + "/a").status_code == 204
        assert web.post(url, json={"id": "b", "text": "next"}).status_code == 200
        assert web.post(url, json=item).status_code == 409
        assert chat_queue.next_item(uid, tid)["id"] == "b"


def test_only_a_winning_replacement_charges_growth(fresh_db, monkeypatch):
    uid = quick_user()
    tid = pk(uid, chats.create_thread(uid, model="offline")["id"])
    item = {"id": "a", "text": "original", "priority": 5}
    chat_queue.put(uid, tid, item)
    chat_queue.put(uid, tid, {"id": "b", "text": "second"})
    chat_queue.hold(uid, tid, "a")
    monkeypatch.setattr(chat_queue, "PER_THREAD_BYTES", _used(tid))
    bigger = {**item, "text": "original!"}
    for priority in (4, 5):
        assert chat_queue.put(uid, tid, {**bigger, "priority": priority}) is True
    for priority, release in ((6, False), (5, True)):
        with pytest.raises(chats.ChatValidationError) as refused:
            chat_queue.put(uid, tid, {**bigger, "priority": priority}, release=release)
        assert refused.value.status_code == 413
    assert chat_queue.items(uid, tid)[0] == {**item, "held": True, "created": 0, "attachments": []}
    assert chat_queue.put(uid, tid, {**item, "text": "smaller"}, release=True) is False
    assert chat_queue.put(uid, tid, {**item, "priority": 6}) is False
    assert chat_queue.next_item(uid, tid)["text"] == "original"


def test_concurrent_admission_includes_assistant_messages(fresh_db, monkeypatch):
    uid = quick_user()
    tid = pk(uid, chats.create_thread(uid, model="offline")["id"])
    monkeypatch.setattr("app.assistant_actions.admit_queued", lambda *args: None)
    chat_queue.put(uid, tid, {"id": "seed", "text": "same"})
    monkeypatch.setattr(chat_queue, "PER_THREAD_BYTES", 2 * _used(tid))
    handoff = {"id": "as-handoff", "text": "same", "_assistant": True}

    def second():
        with pytest.raises(chats.ChatValidationError) as refused:
            chat_queue.put(uid, tid, {"id": "late", "text": "same"})
        assert refused.value.status_code == 413

    _race(lambda: chat_queue.put(uid, tid, handoff), (db, "now"), second)
    assert _used(tid) == chat_queue.PER_THREAD_BYTES
    with pytest.raises(chats.ChatValidationError) as refused:
        chat_queue.put(uid, tid, {**handoff, "id": "as-extra"})
    assert refused.value.status_code == 413
