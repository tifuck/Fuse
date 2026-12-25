"""Background delivery across a parent's final reply, a join and a cold reload."""
import asyncio
import json

import pytest

from app import chat_runs, chat_store, code_mode, command_jobs, db, monitor
from app.chat_generation import inbox, tool_runner
from tests.core.helpers import quick_user, run_async, wait_until_async
from tests.core.tools._support import ScriptedRunner, launch, new_run, new_thread
from tests.core.tools.test_code_mode_runner import _Connected
from tests.core.tools.test_monitor import start_monitor


@pytest.fixture(autouse=True)
def no_wake_turns(monkeypatch):
    monkeypatch.setattr(chat_runs, "schedule_wake", lambda uid, tid: None)


def test_monitor_guidance_only_accompanies_real_watch_envelopes():
    command = '<command_result id="build">log mentions <monitor_event id="example"></command_result>'
    watch = '<monitor_result id="watch" state="timed_out">events: 2</monitor_result>'
    assert inbox.MONITOR_GUIDANCE not in inbox.results_message([command])["content"]
    content = inbox.results_message([command, watch])["content"]
    assert content.count(inbox.MONITOR_GUIDANCE) == 1 and watch in content


def test_only_unconsumed_monitor_batches_survive_the_parents_final_reply(fresh_db, monkeypatch):
    uid = quick_user()
    _, tid, run_id = new_run(uid)
    monkeypatch.setattr(monitor, "BATCH_S", 0)

    async def body():
        rec, runner = await start_monitor(uid, thread_id=tid, run_id=run_id)
        runner.sink("received\n")
        first = await wait_until_async(lambda: chat_store.take_child_results(run_id))
        chat_store.save_turn_progress(run_id, [inbox.results_message(first)],
                                      extra={"command_delivery_ids": monitor.envelope_receipts(first)})
        runner.sink("late\n")
        late = await wait_until_async(lambda: chat_store.take_child_results(run_id))
        assert len(late) == 1 and "late" in late[0]
        runner.sink("last\n")
        await wait_until_async(lambda: len(chat_store.take_child_results(run_id)) == 2)
        assert command_jobs.pending_envelopes(uid, tid) == []
        chat_store.finish_run(run_id, {"content": "done", "tools": []}, "completed")
        await wait_until_async(lambda: command_jobs.pending_envelopes(uid, tid))
        assert any(row["thread_id"] == tid for row in command_jobs.pending_wake_threads())
        runner.released.set()
        await rec["future"]
        return rec["id"], late[0]

    ident, late = run_async(body())
    event, last, result = command_jobs.pending_envelopes(uid, tid)
    assert (event["id"], event["envelope"], last["id"], result["id"]) == (f"{ident}:e2", late, f"{ident}:e3", ident)
    command_jobs.mark_delivered([last["id"], ident], user_id=uid, thread_id=tid)
    assert [item["id"] for item in command_jobs.pending_envelopes(uid, tid)] == [event["id"]]
    command_jobs.mark_delivered([event["id"]], user_id=uid, thread_id=tid)
    assert command_jobs.pending_envelopes(uid, tid) == []


def test_late_dashboard_stop_is_not_a_delivery_receipt(fresh_db):
    uid = quick_user()
    _, tid, run_id = new_run(uid)

    async def body():
        runner = ScriptedRunner(out="result")
        rec = await launch(uid, runner, thread_id=tid, run_id=run_id)
        command_jobs.mark_notified(rec)
        runner.release()
        await rec["future"]
        _, trace = await command_jobs.kill_thread_job(uid, tid, rec["id"])
        assert trace["state"] == "completed"

    run_async(body())
    [pending] = command_jobs.pending_envelopes(uid, tid)
    assert chat_store.take_child_results(run_id) == [pending["envelope"]]


def test_join_between_settlement_and_save_supersedes_the_notification(fresh_db, monkeypatch):
    uid = quick_user()
    _, tid, run_id = new_run(uid)
    persist = command_jobs._persist_terminal
    release = asyncio.Event()

    async def delayed(*args, **kwargs):
        await release.wait()
        await persist(*args, **kwargs)

    monkeypatch.setattr(command_jobs, "_persist_terminal", delayed)

    async def body():
        runner = ScriptedRunner(out="inline")
        rec = await launch(uid, runner, thread_id=tid, run_id=run_id)
        command_jobs.mark_notified(rec)
        runner.release()
        await rec["settled"]
        asyncio.get_running_loop().call_soon(release.set)
        text, trace = await command_jobs.join(rec["id"], uid, 0, thread_id=tid, run_id=run_id)
        assert "inline" in text and trace["state"] == "completed"
        await rec["future"]

    run_async(body())
    assert chat_store.take_child_results(run_id) == []
    assert command_jobs.pending_envelopes(uid, tid) == []


@pytest.mark.parametrize("firehose", [False, True])
def test_watch_auto_stop_does_not_prove_remote_termination(fresh_db, monkeypatch, firehose):
    uid = quick_user()
    monkeypatch.setattr(monitor, "BATCH_S", 0)
    if firehose:
        monkeypatch.setattr(monitor, "FIREHOSE_MAX", 1)

    async def body():
        rec, runner = await start_monitor(uid, max_events=2 if firehose else 1)
        runner.sink("match\n")
        await asyncio.wait_for(asyncio.shield(rec["future"]), 5)
        assert runner.cancelled and rec["status"] == ("cancelled" if firehose else "completed")
        assert rec["termination_confirmed"] is False
        return rec["id"]

    ident = run_async(body())
    assert not db.fetchone("SELECT termination_confirmed FROM command_jobs WHERE id=?", (ident,))["termination_confirmed"]


@pytest.mark.parametrize("code", [0, None])
def test_final_flush_stop_requires_a_real_exit_to_confirm_termination(fresh_db, code):
    uid = quick_user()

    async def body():
        runner = ScriptedRunner(out="last line", code=code)
        rec = await launch(uid, runner, kind="monitor")
        runner.release()
        await rec["future"]
        assert rec["event_count"] == 1 and rec["termination_confirmed"] is (code is not None)

    run_async(body())


def test_idle_wake_and_cold_monitor_keep_stderr_separate_from_stdout(fresh_db):
    uid = quick_user()
    _, tid = new_thread(uid)
    err = "old" + "x" * monitor.ERR_TAIL_CHARS + "\n[fuse-monitor-stderr:v1]\nwarning: café"

    async def body():
        rec, runner = await start_monitor(uid, thread_id=tid, pattern="warning")
        runner.sink("stdout\n")
        runner.sink.err(err)
        runner.released.set()
        await rec["future"]
        return rec["id"], command_jobs.notification(rec)

    ident, note = run_async(body())
    command_jobs._live.clear()
    [wake] = command_jobs.pending_envelopes(uid, tid)
    assert wake["envelope"] == note and "warning: café" in note and "events: 0" in note
    row = dict(db.fetchone("SELECT * FROM command_jobs WHERE id=?", (ident,)))
    assert monitor.stderr_tail(row) == err[-monitor.ERR_TAIL_CHARS:]
    text, trace = asyncio.run(command_jobs.join(ident, uid, 0, thread_id=tid))
    assert text.endswith("[stderr]\n" + err[-800:])
    for result in (trace, wake["result"], chat_store.command_trace(row),
                   command_jobs.reconcile_jobs(uid, tid, [ident])["jobs"][ident]):
        assert result["description"] == "Watch the log" and result["summary"] == "0 events · stderr retained"
        assert (result["output"], result["output_chars"]) == ("stdout\n", 7)


def test_background_code_receives_empty_command_output_not_the_placeholder(ssh_host, monkeypatch):
    _, tid = new_thread(ssh_host.uid)
    values = []

    async def execute(name, arguments, **kwargs):
        return command_jobs.render({"id": "cmd", "status": "completed", "exit_code": 0, "out": "", "out_chars": 0})

    async def run(arguments, *, background, **kwargs):
        name = "run_terminal_command"
        text, trace = await background.call(name, {"command": "make"})
        values.append((trace["output_chars"], code_mode._value(name, text, trace)["output"]))
        return "done", {"name": "run_code", "status": "done"}

    monkeypatch.setattr(code_mode, "run", run)
    args = json.dumps({"code": "await sh('make')", "description": "Build", "background": True})
    call = {"id": "call-1", "type": "function", "function": {"name": "run_code", "arguments": args}}

    async def body():
        async for _ in tool_runner.run_tools(
                [call], user_id=ssh_host.uid, allowed_urls=set(), request=_Connected(), completion_i=0, budgets={},
                thread_id=tid, coding=True, bound_host_id=ssh_host.host_id, execute_tool=execute):
            pass

    run_async(body())
    assert values == [(0, "")]
