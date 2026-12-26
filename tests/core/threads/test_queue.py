"""Server-held composer queue: a queued message sends once when the thread is
idle (no tab needed), retires once, and a tab's own send of the same item is
deduped by its command id."""
import asyncio

import pytest

from app import chat_queue, chat_runs, chat_store, chat_tx, chats, db
from app.chats import ChatValidationError
from tests.core.helpers import fake_provider, make_user, run_async, text_frames
from tests.core.threads.test_lock_order import _race

from ._support import pk, runs_of, settle


def _busy_thread(uid):
    thread = chats.create_thread(uid, model="offline")
    run = chat_store.start_turn(uid, thread["id"], "first", thread["revision"], None)["run"]
    return thread, run


def _user_texts(uid, thread_id):
    return [m["content"] for m in chats.get_thread(uid, thread_id)["messages"] if m["role"] == "user"]


def test_a_queued_message_sends_once_when_the_turn_ends(fresh_db):
    uid = make_user()
    thread, run = _busy_thread(uid)
    numeric = pk(uid, thread["id"])
    item = {"id": "q-1", "text": "second", "created": 1}

    async def body():
        # Queued while the turn runs: held server-side, nothing starts.
        assert await chat_runs.queue_message(uid, numeric, item) == (False, False)
        await asyncio.to_thread(chat_store.finish_run, run["id"], {"content": "one"}, "completed")
        sent = await chat_runs.start_queued(uid, numeric)
        await settle()
        again = await chat_runs.start_queued(uid, numeric)
        return sent, again

    with fake_provider(text_frames("two")):
        sent, again = run_async(body())

    assert (sent, again) == ("q-1", None)
    assert _user_texts(uid, thread["id"]) == ["first", "second"]
    assert [r["status"] for r in runs_of(uid, thread["id"])] == ["completed", "completed"]
    assert chat_queue.next_item(uid, numeric) is None
    # The tab still had a copy and sends it too: the command ledger dedupes it.
    resent = chat_store.start_turn(uid, thread["id"], "second", None, chat_queue.command_id("q-1"))
    assert resent["idempotent"] is True
    # A late mirror write of the accepted item never queues it again.
    assert chat_queue.put(uid, numeric, item) is None
    assert chat_queue.next_item(uid, numeric) is None
    assert _user_texts(uid, thread["id"]) == ["first", "second"]


def test_a_permanent_conflict_holds_the_item_instead_of_blocking_the_queue(fresh_db):
    uid = make_user()
    thread = chats.create_thread(uid, model="offline")
    numeric = pk(uid, thread["id"])
    chat_queue.put(uid, numeric, {"id": "q-1", "text": "second", "created": 1})
    chat_queue.put(uid, numeric, {"id": "q-2", "text": "third", "created": 2})
    # A tab then sent the item edited: its command id names a different
    # request, and every retry of the queued copy fails the same way.
    used = chat_store.start_turn(uid, thread["id"], "second, edited", None, chat_queue.command_id("q-1"))["run"]
    chat_store.finish_run(used["id"], {"content": "done"}, "completed")

    with pytest.raises(ChatValidationError, match="command_id already used"):
        run_async(chat_runs.start_queued(uid, numeric))
    assert chat_queue.next_item(uid, numeric)["id"] == "q-2"


def test_send_now_goes_first_and_its_priority_is_never_lowered(fresh_db):
    uid = make_user()
    thread, _ = _busy_thread(uid)
    numeric = pk(uid, thread["id"])
    chat_queue.put(uid, numeric, {"id": "a", "text": "older", "created": 1})
    chat_queue.put(uid, numeric, {"id": "b", "text": "newer", "created": 2})
    assert chat_queue.next_item(uid, numeric)["id"] == "a"

    chat_queue.put(uid, numeric, {"id": "b", "text": "newer", "created": 2, "priority": 5})
    # A slower, earlier mirror write without the priority arrives afterwards.
    chat_queue.put(uid, numeric, {"id": "b", "text": "newer", "created": 2, "priority": 0})
    assert chat_queue.next_item(uid, numeric)["id"] == "b"


def test_send_now_keeps_its_settings_when_an_earlier_mirror_arrives_late(fresh_db):
    uid = make_user()
    thread, _ = _busy_thread(uid)
    numeric = pk(uid, thread["id"])
    item = {"id": "q", "text": "next", "created": 1, "model": "old"}
    settings = {"model": "new", "tools": [], "context": "use this", "reasoning_effort": "high"}
    chat_queue.put(uid, numeric, {**item, **settings, "priority": 5}, release=True)
    for priority in (0, 5):
        chat_queue.put(uid, numeric, {**item, "priority": priority})
        selected = chat_queue.next_item(uid, numeric)
        assert {key: selected[key] for key in settings} == settings
    assert chat_queue.hold(uid, numeric)
    assert chat_queue.put(uid, numeric, item) is True
    assert chat_queue.put(uid, numeric, {**item, "priority": 5, "model": "resumed"}, release=True) is False
    assert chat_queue.next_item(uid, numeric)["model"] == "resumed"


def test_stop_holds_only_what_was_queued_before_it_until_send_now(fresh_db):
    uid = make_user()
    thread, _ = _busy_thread(uid)
    numeric = pk(uid, thread["id"])
    chat_queue.put(uid, numeric, {"id": "before", "text": "queued before stop", "created": 10})
    chat_queue.put(uid, numeric, {"id": "after", "text": "typed while stopping", "created": 20})

    chat_queue.hold(uid, numeric, before=15)
    assert chat_queue.next_item(uid, numeric)["id"] == "after"
    chat_queue.delete(uid, numeric, "after")
    assert chat_queue.next_item(uid, numeric) is None
    # An ordinary mirror write keeps the hold; Send now releases it.
    assert chat_queue.put(uid, numeric, {"id": "before", "text": "queued before stop", "created": 10}) is True
    assert chat_queue.put(uid, numeric, {"id": "before", "text": "queued before stop", "created": 10}, release=True) is False
    assert chat_queue.next_item(uid, numeric)["id"] == "before"
    assert chat_queue.pending_threads() == [{"user_id": uid, "thread_id": numeric}]


def test_the_queue_is_bounded_and_per_account(fresh_db):
    uid, other = make_user(), make_user("other@core.test")
    thread, _ = _busy_thread(uid)
    numeric = pk(uid, thread["id"])
    for n in range(chat_queue.PER_THREAD):
        chat_queue.put(uid, numeric, {"id": f"i{n}", "text": "x", "created": n})

    with pytest.raises(ChatValidationError) as full:
        chat_queue.put(uid, numeric, {"id": "one-more", "text": "x", "created": 999})
    assert full.value.status_code == 413
    # Another account names this thread's id: it reads, writes and deletes nothing.
    assert chat_queue.next_item(other, numeric) is None
    chat_queue.delete(other, numeric, "i0")
    with pytest.raises(ChatValidationError) as foreign:
        chat_queue.put(other, numeric, {"id": "i0", "text": "hijacked", "created": 0, "priority": 9})
    assert foreign.value.status_code == 404
    item = chat_queue.next_item(uid, numeric)
    assert (item["id"], item["text"]) == ("i0", "x")


def test_a_mirror_write_racing_stop_or_send_now_never_undoes_them(fresh_db):
    uid = make_user()
    thread, _ = _busy_thread(uid)
    numeric = pk(uid, thread["id"])
    chat_queue.put(uid, numeric, {"id": "a", "text": "older", "created": 1})
    chat_queue.put(uid, numeric, {"id": "b", "text": "typed after stop", "created": 20})
    # A tab's plain mirror write has read the row when Stop holds it:
    # its write keeps the hold.
    mirror = lambda: chat_queue.put(uid, numeric, {"id": "a", "text": "older", "created": 1})
    _race(mirror, (db, "now"), lambda: chat_queue.hold(uid, numeric, before=10))
    assert chat_queue.next_item(uid, numeric)["id"] == "b"
    assert chat_queue.put(uid, numeric, {"id": "a", "text": "older", "created": 1}) is True

    # Send now raises b's priority meanwhile: the stale write keeps it.
    chat_queue.put(uid, numeric, {"id": "c", "text": "third", "created": 30})
    stale = lambda: chat_queue.put(uid, numeric, {"id": "b", "text": "typed after stop", "created": 20})
    _race(stale, (db, "now"),
          lambda: chat_queue.put(uid, numeric, {"id": "b", "text": "typed after stop", "created": 20, "priority": 5}))
    chat_queue.put(uid, numeric, {"id": "c", "text": "third", "created": 30, "priority": 4})
    assert chat_queue.next_item(uid, numeric)["id"] == "b"


def test_a_client_cannot_queue_under_reserved_legacy_ids(fresh_db):
    uid = make_user()
    numeric = pk(uid, chats.create_thread(uid, model="offline")["id"])

    with pytest.raises(ChatValidationError, match="reserved") as refused:
        chat_queue.put(uid, numeric, {"id": "as-1", "text": "hello"})
    assert refused.value.status_code == 422
    assert chat_queue.next_item(uid, numeric) is None


def test_every_device_reads_the_queue_and_hears_each_change(fresh_db):
    uid, other = make_user(), make_user("other@core.test")
    thread, _ = _busy_thread(uid)
    numeric = pk(uid, thread["id"])

    def changes(act):
        before = chat_tx.cursor(uid)
        act()
        return [e["thread_id"] for e in chat_tx.events_after(uid, before) if e["type"] == "queue.updated"]

    assert changes(lambda: chat_queue.put(uid, numeric, {"id": "a", "text": "first", "created": 1})) == [thread["id"]]
    chat_queue.put(uid, numeric, {"id": "b", "text": "second", "created": 2})
    assert changes(lambda: chat_queue.hold(uid, numeric, before=1)) == [thread["id"]]
    first, second = chat_queue.items(uid, numeric, have={"b"})
    assert first == {"id": "a", "text": "first", "attachments": [], "priority": 0, "created": 1, "held": True}
    assert second == {"id": "b", "priority": 0, "created": 2, "held": False}
    assert chats.get_thread(uid, thread["id"])["queued_count"] == 2
    assert chat_queue.items(other, numeric) == []

    assert changes(lambda: chat_queue.delete(uid, numeric, "a")) == [thread["id"]]
    assert changes(lambda: chat_queue.retire(uid, numeric, "b")) == [thread["id"]]
    assert chat_queue.items(uid, numeric) == []
