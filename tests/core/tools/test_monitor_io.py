"""Job SQL and monitor matching must not run on the connector receive loop."""
import asyncio
import threading

import pytest

from app import chat_runs, chat_store, command_jobs, db, monitor
from tests.core.helpers import quick_user, run_async, wait_until_async
from tests.core.tools._support import ScriptedRunner, launch, new_run


def record_transactions(patch):
    threads = []
    tx = db.tx

    def recorded(**kwargs):
        threads.append(threading.get_ident())
        return tx(**kwargs)

    patch.setattr(db, "tx", recorded)
    return threads


@pytest.mark.parametrize("kind, notify", [("monitor", 1), ("code", 1), ("command", 0)])
def test_launch_saves_initial_notification_in_one_transaction(fresh_db, monkeypatch, kind, notify):
    uid = quick_user()
    command_jobs.ensure_schema()

    async def body():
        runner = ScriptedRunner()
        with monkeypatch.context() as patch:
            threads = record_transactions(patch)
            rec = await launch(uid, runner, kind=kind)
        assert len(threads) == 1 and threads[0] != threading.get_ident()
        assert db.fetchone("SELECT notify FROM command_jobs WHERE id=?", (rec["id"],))["notify"] == notify
        runner.release()
        await rec["future"]

    run_async(body())


@pytest.mark.parametrize("kill, cold", [(False, True), (True, True), (True, False)])
def test_job_lookup_and_terminal_receipt_stay_off_the_loop(fresh_db, monkeypatch, kill, cold):
    uid = quick_user()
    _, tid, run_id = new_run(uid)
    monkeypatch.setattr(chat_runs, "schedule_wake", lambda uid, tid: None)

    async def body():
        runner = ScriptedRunner(out="finished")
        rec = await launch(uid, runner, kind="code", thread_id=tid, run_id=run_id)
        runner.release()
        await rec["future"]
        assert chat_store.take_child_results(run_id)
        if cold:
            command_jobs._live.pop(rec["id"])
        call = command_jobs.kill_async if kill else command_jobs.join
        args = (rec["id"], uid) if kill else (rec["id"], uid, 0)
        with monkeypatch.context() as patch:
            threads = record_transactions(patch)
            _, denied = await call(*args, thread_id=tid + 1)
            _, result = await call(*args, thread_id=tid)
        assert denied["error"] == "not found" and result["state"] == "completed"
        assert threads and threading.get_ident() not in threads
        assert chat_store.take_child_results(run_id) == []
        assert db.fetchone("SELECT delivered FROM command_jobs WHERE id=?", (rec["id"],))["delivered"] == 1

    run_async(body())


def test_slow_match_does_not_block_input_and_final_batch_returns_on_the_loop():
    entered, release = threading.Event(), threading.Event()
    scans, batches = [], []
    owner = threading.get_ident()

    class Pattern:
        def search(self, line, *, timeout):
            scans.append((line, threading.get_ident()))
            if line == "one" and threading.get_ident() != owner:
                entered.set()
                release.wait(5)
            return monitor.compile_pattern(".").search(line, timeout=timeout)

    async def body():
        batcher = monitor.LineBatcher({"_pattern": Pattern()},
                                      lambda lines, overflow: batches.append((lines, threading.get_ident())))
        batcher.feed("one\ntw")
        try:
            await wait_until_async(entered.is_set)
            batcher.feed("o\n")
            batcher.feed("three")
        finally:
            release.set()
        await batcher.close()

    asyncio.run(body())
    assert [line for line, _ in scans] == ["one", "two", "three"]
    assert all(thread != owner for _, thread in scans)
    assert batches == [(["one", "two", "three"], owner)]


def test_kill_during_a_scan_does_not_publish_a_late_match(fresh_db, monkeypatch):
    uid = quick_user()
    entered, release = threading.Event(), threading.Event()
    owner = threading.get_ident()

    def match(line, pattern):
        entered.set()
        if threading.get_ident() != owner:
            release.wait(5)
        return 0

    monkeypatch.setattr(monitor, "_match_start", match)

    async def body():
        runner = ScriptedRunner(out="match\n")
        rec = await launch(uid, runner, kind="monitor", pattern="match")
        try:
            await wait_until_async(entered.is_set)
            _, trace = await command_jobs.kill_async(rec["id"], uid)
            assert trace["state"] == "cancelling"
        finally:
            release.set()
        await rec["future"]
        assert runner.cancelled and rec["status"] == "cancelled"
        assert rec["event_count"] == 0 and rec["pending_events"] == []

    run_async(body())


def test_a_full_match_queue_reports_loss_without_splicing_lines_across_restart(monkeypatch):
    monkeypatch.setattr(monitor, "MAX_QUEUED_CHARS", 8)
    seen = []

    def batch(lines, overflow):
        seen.extend(lines)

    async def body():
        first = monitor.LineBatcher({}, batch)
        first.feed("one\npart")
        first.feed("lost\nstill lost")
        held = await first.freeze()
        assert seen == []
        second = monitor.LineBatcher({}, batch)
        second.restore(held)
        second.feed("end\ntwo\n")
        await second.close()

    asyncio.run(body())
    assert seen[:2] == ["one", "two"]
    assert len(seen) == 3 and seen[2].startswith("… 2 lines not checked:")
