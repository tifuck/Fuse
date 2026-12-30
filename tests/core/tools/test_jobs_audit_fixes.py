"""Receipts, monitor limits and subagent ownership, with scripted runners only."""
import asyncio
import json

import pytest

from app import chat_children, chat_runs, chat_store, chat_tx, command_jobs, db, monitor
from app.chat_generation.tool_jobs import ToolJob
from tests.core.agents._support import child, coding_user, parent_and_thread
from tests.core.helpers import quick_user, run_async, wait_until_async
from tests.core.tools._support import ScriptedRunner, launch, new_run, new_thread


@pytest.fixture(autouse=True)
def wakes(monkeypatch):
    calls = []
    monkeypatch.setattr(chat_runs, "schedule_wake", lambda uid, tid: calls.append((uid, tid)))
    return calls


def stored(rec):
    return db.fetchone("SELECT delivered,resume_state,termination_confirmed FROM command_jobs WHERE id=?", (rec["id"],))


@pytest.mark.parametrize("name", ["get_command_output", "kill_command"])
def test_inline_result_waits_for_the_tool_checkpoint(fresh_db, name):
    uid = quick_user()
    _, tid, run = new_run(uid)

    async def body():
        runner = ScriptedRunner(out="answer")
        rec = await launch(uid, runner, thread_id=tid, run_id=run)
        command_jobs.mark_notified(rec)
        runner.release()
        await rec["future"]
        job = ToolJob(0, "call", name, "{}", "event")
        with command_jobs.defer_inline_receipts(job):
            if name == "kill_command":
                job.text, job.trace = await command_jobs.kill_async(rec["id"], uid, thread_id=tid)
            else:
                job.text, job.trace = await command_jobs.join(rec["id"], uid, 0, thread_id=tid, run_id=run)
        job.done = True
        with command_jobs.checkpoint_receipts([job]):
            await asyncio.to_thread(chat_store.save_turn_progress, run, [{"role": "user", "content": job.text}])
            assert not stored(rec)["delivered"] and chat_store.take_child_results(run)
            message = {"role": "tool", "tool_call_id": "call", "content": job.text}
            await asyncio.to_thread(chat_store.save_turn_progress, run, [message])
        assert stored(rec)["delivered"] and not chat_store.take_child_results(run)
        # A late supervisor cannot put the same envelope back.
        chat_store.queue_child_result(run, command_jobs.notification(rec), child_id=rec["id"])
        assert not chat_store.take_child_results(run)

    run_async(body())


def test_zero_wait_join_does_not_wait_for_the_terminal_write(fresh_db, monkeypatch):
    uid = quick_user()
    _, tid, run = new_run(uid)
    persist = command_jobs._persist_terminal
    gate = asyncio.Event()

    async def delayed(*args, **kwargs):
        await gate.wait()
        await persist(*args, **kwargs)

    monkeypatch.setattr(command_jobs, "_persist_terminal", delayed)

    async def body():
        runner = ScriptedRunner(out="ready")
        rec = await launch(uid, runner, thread_id=tid, run_id=run)
        command_jobs.mark_notified(rec)
        runner.release()
        await rec["settled"]
        try:
            text, _ = await asyncio.wait_for(command_jobs.join(rec["id"], uid, 0), 2)
            assert "ready" in text and not rec["future"].done()
        finally:
            gate.set()
        await rec["future"]
        assert stored(rec)["delivered"] and not chat_store.take_child_results(run)

    run_async(body())


@pytest.mark.parametrize("ws", [False, True])
def test_unreceipted_batches_survive_pruning_and_restart(fresh_db, monkeypatch, ws):
    uid = quick_user()
    _, tid, run = new_run(uid)
    monkeypatch.setattr(command_jobs, "JOB_CAP", 1)

    async def body():
        runner = ScriptedRunner(out="matched\n")
        opts = {"url": "wss://feed.invalid/", "command": ""} if ws else {}
        rec = await launch(uid, runner, kind="monitor", thread_id=tid, run_id=run if ws else None, **opts)
        runner.release()
        await rec["future"]
        other = ScriptedRunner()
        next_job = await launch(uid, other)
        other.release()
        await next_job["future"]
        return rec["id"]

    ident = run_async(body())
    chat_store.finish_run(run, {"content": "done", "tools": []}, "completed")
    expected = [f"{ident}:e1", ident]
    assert [item["id"] for item in command_jobs.pending_envelopes(uid, tid)] == expected
    command_jobs._live.clear()
    command_jobs.recover()
    assert [item["id"] for item in command_jobs.pending_envelopes(uid, tid)] == expected
    command_jobs.mark_delivered(expected, user_id=uid, thread_id=tid)
    command_jobs._live.clear()
    command_jobs.recover()
    assert not command_jobs.pending_envelopes(uid, tid)


def test_full_subagent_queue_does_not_receipt_a_rejected_job(fresh_db, monkeypatch, wakes):
    uid = coding_user()
    thread, root = parent_and_thread(uid)
    run = child(uid, thread, root)["id"]
    monkeypatch.setattr(chat_children, "PENDING_CHILD_RESULTS", 1)
    monkeypatch.setattr(chat_children, "PENDING_OWN_RESULTS", 1)
    monkeypatch.setattr(command_jobs, "QUEUE_RETRY_DELAYS", ())
    assert chat_store.queue_child_result(run, "first", child_id="first")

    async def body():
        runner = ScriptedRunner(out="second")
        rec = await launch(uid, runner, kind="code", thread_id=root["thread_id"], run_id=run)
        runner.release()
        await rec["future"]
        assert not stored(rec)["delivered"]

    run_async(body())
    assert chat_store.take_child_results(run) == ["first"] and not wakes


def test_missing_child_owner_never_becomes_a_main_agent_wake(fresh_db, wakes):
    uid = coding_user()
    thread, root = parent_and_thread(uid)
    tid = root["thread_id"]
    run = child(uid, thread, root)["id"]

    async def body():
        runner = ScriptedRunner(out="child-only\n")
        rec = await launch(uid, runner, kind="monitor", thread_id=tid, run_id=run)
        runner.release()
        await rec["future"]
        assert json.loads(stored(rec)["resume_state"])["child_owner"]

    run_async(body())
    db.execute("DELETE FROM chat_runs WHERE id=?", (run,))
    assert not command_jobs.pending_envelopes(uid, tid)
    command_jobs._live.clear()
    command_jobs.recover()
    assert not command_jobs.pending_envelopes(uid, tid)
    assert not command_jobs.pending_wake_threads() and not wakes


def test_purging_a_subagent_cancels_its_monitor_after_commit(fresh_db, wakes):
    uid = coding_user()
    thread, root = parent_and_thread(uid)
    tid = root["thread_id"]
    run = child(uid, thread, root)["id"]

    async def body():
        runner = ScriptedRunner()
        rec = await launch(uid, runner, kind="monitor", thread_id=tid, run_id=run)
        await runner.started.wait()
        chat_store.finish_run(run, {"content": "done", "tools": []}, "completed")
        with chat_tx.transaction() as conn:
            assert chat_store.purge_orphan_subagents(conn, uid, tid, []) == [run]
            assert rec["status"] == "running"
        await asyncio.wait_for(asyncio.shield(rec["future"]), 2)
        assert runner.cancelled and stored(rec)["delivered"]

    run_async(body())
    assert not wakes and not command_jobs.pending_envelopes(uid, tid)


def test_prestart_cancel_waits_for_detached_executor_cleanup(fresh_db):
    uid = quick_user()

    async def body():
        entered, release = asyncio.Event(), asyncio.Event()

        async def stop():
            entered.set()
            await release.wait()

        runner = ScriptedRunner()
        rec = await launch(uid, runner, kind="code", on_prestart_cancel=stop)
        await command_jobs.kill_async(rec["id"], uid)
        await wait_until_async(entered.is_set)
        assert not rec["termination_confirmed"] and not runner.started.is_set()
        release.set()
        await rec["future"]
        assert rec["termination_confirmed"] and stored(rec)["termination_confirmed"]

    run_async(body())


def test_websocket_query_is_not_shortened(monkeypatch):
    monkeypatch.setattr(monitor.socket, "getaddrinfo", lambda *a, **kw: [(2, 1, 6, "", ("93.184.216.34", 443))])
    url = "wss://feed.example.com/live?filter=" + "x" * 1200 + "&last=1"
    assert monitor.public_ws_url(url) == url
    assert not monitor.public_ws_url(url + "x" * 900)


@pytest.mark.parametrize("room", [40, 43])
def test_omission_note_only_counts_matches_within_the_limit(fresh_db, room):
    uid = quick_user()
    _, tid = new_thread(uid)

    async def body():
        runner = ScriptedRunner(out="match\n" * 60)
        rec = await launch(uid, runner, kind="monitor", max_events=room, thread_id=tid)
        runner.release()
        await rec["future"]

    run_async(body())
    event = command_jobs.pending_envelopes(uid, tid)[0]["envelope"]
    assert ("omitted" not in event if room == 40 else "… 3 more lines in this batch omitted" in event)


def test_ambiguous_child_prefix_is_not_a_choice(fresh_db):
    uid = coding_user()
    thread, root = parent_and_thread(uid)
    for suffix in ("1", "2"):
        run = child(uid, thread, root)
        db.execute("UPDATE chat_runs SET id=? WHERE id=?", ("abcd1234-" + suffix, run["id"]))
    with pytest.raises(ValueError, match="Ambiguous subagent id prefix"):
        chat_store.resolve_child_run(uid, "abcd1234", thread_id=thread["id"])
    assert chat_store.resolve_child_run(uid, "abcd1234-2", thread_id=thread["id"])["id"] == "abcd1234-2"


def test_complete_code_output_is_not_labeled_as_a_tail():
    rec = {"id": "abc", "kind": "code", "status": "completed", "out": "x" * 15000, "out_chars": 15000}
    text = command_jobs.notification(rec)
    assert rec["out"] in text and "retained tail" not in text
    assert "retained tail" in command_jobs.notification({**rec, "out_chars": 15001})
    assert "retained tail" in command_jobs.notification({**rec, "kind": "command"})
