"""One chat worker per database: a MariaDB named lock, not a file lock, so a
second process on the same database is refused whatever folder it runs from,
and a process whose lock connection dropped takes the lock back or stops
acting as the worker."""
import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app import db, main, worker_lease
from app.config import settings
from app.main import WorkerLock
from tests.core.helpers import wait_until


def test_second_worker_on_the_same_database_is_refused_and_a_dropped_lock_moves(fresh_db):
    first, second = WorkerLock(settings.database_url), WorkerLock(settings.database_url)
    try:
        assert first.acquire()
        assert not second.acquire()
        assert first.held()
        first._conn._raw.close()  # the lock connection drops: MariaDB releases the lock
        assert second.acquire(wait=5)  # the server frees it once it sees the disconnect
        assert not first.held()
        second.close()
        wait_until(first.held, message="the lock never came back")
    finally:
        first.close()
        second.close()


def test_lost_serving_lease_fences_inflight_writes_and_cannot_rejoin(fresh_db, monkeypatch):
    first, second = WorkerLock(settings.database_url), WorkerLock(settings.database_url)
    try:
        assert first.acquire()
        with monkeypatch.context() as patch:
            patch.setattr(worker_lease, "owner", first.session_id)
            assert main._database_health() == (True, True)
            with pytest.raises(worker_lease.LostWorker):
                with db.tx() as conn:
                    conn.execute("INSERT INTO schema_meta(key,value) VALUES('worker_guard_test','stale')")
                    first.close()
                    assert second.acquire(wait=5)
            assert main._database_health() == (True, False)
            assert not db.fetchone("SELECT 1 FROM schema_meta WHERE key='worker_guard_test'")
            second.close()
            assert not first.held()
    finally:
        first.close()
        second.close()


def test_displaced_worker_does_not_reap_or_dispatch_from_an_open_tab(fresh_db, monkeypatch):
    from app import chat_runs, chat_tools
    from app.web.chat import _reap_and_resume

    reap = Mock()
    monkeypatch.setattr(chat_runs, "reap_orphans", reap)
    monkeypatch.setattr(worker_lease, "owner", -1)
    asyncio.run(_reap_and_resume(1))
    reap.assert_not_called()
    with pytest.raises(worker_lease.LostWorker):
        asyncio.run(chat_tools.execute_tool("read_file", "{}", user_id=1, allowed_urls=set()))


def test_release_marker_requires_consecutive_healthy_checks(monkeypatch):
    samples = iter([True, False, True, True])
    checks = []

    async def state():
        checks.append(next(samples))
        return (checks[-1],)

    record = Mock()
    monkeypatch.setattr(main, "_health_state", state)
    monkeypatch.setattr(main, "HEALTHY_AFTER", 0)
    monkeypatch.setattr(main, "_REFRESH_INTERVAL", 0)
    monkeypatch.setattr(main.changelog, "record_healthy", record)
    asyncio.run(main._healthy_marker())
    assert checks == [True, False, True, True]
    record.assert_called_once_with()


def test_readiness_requires_progress_and_live_schedulers():
    state = SimpleNamespace()
    for name in main._CRITICAL_LOOPS:
        setattr(state, name + "_beat", 500)
        setattr(state, ("usage_walk" if name == "walk" else name) + "_task", SimpleNamespace(done=lambda: False))
    assert not main._stopped_loops(state, 501)
    state.watches_task.done = lambda: True
    state.schedules_beat = state.maintenance_beat = 0
    assert set(main._stopped_loops(state, 501)) == {"watches", "schedules", "maintenance"}
