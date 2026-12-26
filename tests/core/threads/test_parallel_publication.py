"""Independent user transactions, FIFO retry and bounded publisher shutdown."""
import asyncio
import threading

import pymysql
import pytest

from app import chat_pub
from tests.core.helpers import quick_user, run_async, wait_until_async
from ._support import events


def test_locked_user_retries_before_later_items_while_other_users_commit(fresh_db, monkeypatch):
    alice, bob = quick_user(), quick_user("bob@core.test")
    monkeypatch.setattr(chat_pub, "_PUB_BATCH", 1)
    entered, release = threading.Event(), threading.Event()
    attempts = []

    def conflict_once():
        attempts.append(True)
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
            raise pymysql.err.OperationalError(1205, "lock wait timeout")
        return False

    async def body():
        loop = asyncio.get_running_loop()
        first, second, other = [loop.create_future() for _ in range(3)]
        chat_pub.start_publisher()
        try:
            chat_pub.publish(alice, "test.first", future=first, stale=conflict_once)
            await wait_until_async(entered.is_set)
            chat_pub.publish(alice, "test.next", future=second)
            chat_pub.publish(bob, "test.other", future=other)
            await asyncio.wait_for(asyncio.shield(other), 5)
            assert not first.done() and not second.done()
        finally:
            release.set()
            await chat_pub.stop_publisher()
        assert first.result() < second.result()

    run_async(body())
    assert len(attempts) == 2
    assert [e["type"] for e in events(alice)] == ["test.first", "test.next"]
    assert [e["type"] for e in events(bob)] == ["test.other"]


def test_publication_limits_workers_and_counts_in_flight_against_queue_depth(fresh_db, monkeypatch):
    users = [quick_user(f"user{i}@core.test") for i in range(5)]
    monkeypatch.setattr(chat_pub, "_PUB_WORKERS", 2)
    monkeypatch.setattr(chat_pub, "_PUB_MAX_DEPTH", len(users))
    release, lock = threading.Event(), threading.Lock()
    active, peak = 0, 0

    def hold():
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            assert release.wait(10)
        finally:
            with lock:
                active -= 1
        return False

    async def body():
        loop = asyncio.get_running_loop()
        futures = [loop.create_future() for _ in users]
        chat_pub.start_publisher()
        try:
            for uid, future in zip(users, futures):
                chat_pub.publish(uid, "test.live", stale=hold, future=future)
            await wait_until_async(lambda: peak >= 2)
            with pytest.raises(RuntimeError, match="queue is full"):
                chat_pub.publish(users[0], "test.excess")
        finally:
            release.set()
            await chat_pub.stop_publisher()
        assert all(f.result() for f in futures)

    run_async(body())
    assert peak == 2
    chat_pub.publish(users[0], "test.direct")
    assert [e["type"] for e in events(users[0])] == ["test.live", "test.direct"]
