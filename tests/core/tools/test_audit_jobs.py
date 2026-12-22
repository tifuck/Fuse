"""Command jobs that end between two owners, and what a tool round keeps of its calls."""
import asyncio
import contextlib
import json
import threading
import time

import pytest

from app import chat_runs, chat_store, command_jobs, db, workspace
from app.chat_generation import tool_jobs
from tests.core.helpers import quick_user, run_async, wait_until
from tests.core.tools._support import ScriptedRunner, launch, make_host, new_run
from tests.core.tools.test_shell import arrive_until_returned, tool
from tests.core.tools.test_step_gate import Exec, call, one_round


@pytest.fixture(autouse=True)
def wakes(monkeypatch):
    calls = []
    monkeypatch.setattr(chat_runs, "schedule_wake", lambda uid, tid: calls.append((uid, tid)))
    return calls


def row(job_id):
    return db.fetchone("SELECT * FROM command_jobs WHERE id=?", (job_id,))


def test_a_result_its_subagent_never_read_is_settled_once_that_run_ends(fresh_db):
    uid = quick_user()
    _, tid, parent = new_run(uid)
    children = [new_run(uid)[2] for _ in range(2)]
    for child in children:
        db.execute("UPDATE chat_runs SET parent_run_id=? WHERE id=?", (parent, child))

    async def body():
        ids = []
        for run_id in (parent, *children):
            runner = ScriptedRunner(out="done\n")
            rec = await launch(uid, runner, thread_id=tid, run_id=run_id)
            command_jobs.mark_notified(rec)
            runner.release()
            await rec["future"]
            ids.append(rec["id"])
        return ids

    of_root, of_ended, of_live = run_async(body())
    db.execute("UPDATE chat_runs SET status='completed' WHERE id=?", (children[0],))
    command_jobs._live.clear()  # a restart: only the rows are left
    command_jobs.cancel_orphans()

    assert [row(ident)["delivered"] for ident in (of_root, of_ended, of_live)] == [0, 1, 0]


@pytest.mark.parametrize("background", [False, True])
def test_a_command_that_ends_during_its_handoff_is_returned_once(ssh_host, monkeypatch, background):
    build = ssh_host.shell.on("make build", out="built\n", hold=True)
    _, tid, run_id = new_run(ssh_host.uid)
    mark = command_jobs.mark_notified

    async def body():
        loop = asyncio.get_running_loop()

        def ends_meanwhile(rec):
            mark(rec)
            loop.call_soon_threadsafe(build.release)
            wait_until(lambda: rec["status"] in command_jobs.TERMINAL)

        monkeypatch.setattr(command_jobs, "mark_notified", ends_meanwhile)
        started = asyncio.create_task(tool(ssh_host, "run_terminal_command", run_id=run_id, thread_id=tid,
                                           command="make build", background=background))
        text, rec = await (started if background else arrive_until_returned(started, run_id))
        await command_jobs._live[rec["id"]]["future"]
        return text, rec

    text, rec = run_async(body())

    assert "built" in text and "moved to the background" not in text and rec["state"] == "completed"
    assert chat_store.take_child_results(run_id) == []
    assert command_jobs.pending_envelopes(ssh_host.uid, tid) == []


def test_a_panel_stop_needs_no_database_on_the_event_loop(fresh_db, monkeypatch):
    uid = quick_user()
    _, tid, _ = new_run(uid)
    real_tx = db.tx

    async def body():
        rec = await launch(uid, ScriptedRunner(), thread_id=tid)
        loop_thread = threading.get_ident()

        @contextlib.contextmanager
        def off_loop_tx():
            if threading.get_ident() == loop_thread:
                raise RuntimeError("database used on the event loop")
            with real_tx() as conn:
                yield conn

        monkeypatch.setattr(db, "tx", off_loop_tx)
        _, trace = await command_jobs.kill_thread_job(uid, tid, rec["id"])
        await rec["future"]
        monkeypatch.setattr(db, "tx", real_tx)
        return rec["id"], trace

    job_id, trace = run_async(body())

    assert trace["state"] == "cancelling" and row(job_id)["status"] == "cancelled"
    [item] = command_jobs.pending_envelopes(uid, tid)
    assert "Stopped by the user" in item["envelope"]


def test_a_moved_command_reports_the_limit_counted_from_the_move(fresh_db):
    uid = quick_user()
    limit = command_jobs.BACKGROUND_DEFAULT_MS

    async def body():
        runner = ScriptedRunner()
        rec = await launch(uid, runner, background=False, timeout_ms=limit + 600_000)
        rec["started"] = time.monotonic() - 5  # moved early, 5 s into a 10 minute wait
        command_jobs.arm_background(rec)
        command_jobs.mark_notified(rec)
        trace, stored = command_jobs.render(rec)[1], row(rec["id"])
        runner.release()
        await rec["future"]
        return trace, stored

    trace, stored = run_async(body())

    assert limit + 5_000 <= trace["timeout_ms"] < limit + 600_000
    assert stored["timeout_ms"] == trace["timeout_ms"]


def test_a_host_lists_results_share_one_limit_and_keep_every_exit_status():
    hosts = [f"h{i}" for i in range(workspace.HOST_LIST_MAX)]
    jobs = [tool_jobs.ToolJob(
        orig_index=0, call_id="c1", name="run_terminal_command", arguments=json.dumps({"command": "make", "host": host}),
        event_id=f"ts_0_0_{i}", done=True,
        text=f"From host {host}:\nstatus: completed\nexit_code: {i}\n\n" + ("ok" if i < 2 else "x" * 12_000 + f"end of {host}"),
    ) for i, host in enumerate(hosts)]

    content = tool_jobs._tool_messages(jobs)[1]["content"]

    assert len(content) <= tool_jobs.HOSTS_RESULT_CHARS
    parts = content.split("\n\nFrom host ")
    assert len(parts) == len(hosts)
    for i, (host, part) in enumerate(zip(hosts, parts)):
        assert part.removeprefix("From host ").startswith(f"{host}:\nstatus: completed\nexit_code: {i}\n")
        assert part.endswith("\n\nok" if i < 2 else f"end of {host}")
    assert tool_jobs._provider_snapshot([], jobs)[1]["content"] == content


def test_a_host_list_is_resolved_off_the_event_loop(ssh_host, monkeypatch):
    make_host(ssh_host.uid, "box2", default_cwd="/srv")
    resolve, threads = workspace.host_list, []

    def recorded(*args):
        threads.append(threading.get_ident())
        return resolve(*args)

    monkeypatch.setattr(workspace, "host_list", recorded)
    execute = Exec()
    one_round(ssh_host, [call(0, "run_terminal_command", command="uptime", host=["box2", "box"])], execute)

    assert sorted(host for _, _, host in execute.calls) == ["box", "box2"]
    assert len(threads) == 1 and threads[0] != threading.get_ident()


@pytest.mark.parametrize("args", [
    {"edits": [{"old_string": "PAGE old", "new_string": "PAGE new", "replace_all": True}]},
    {"edits": {"old_string": "PAGE old", "new_string": "PAGE new"}},
    {"old_string": "PAGE old", "new_string": "PAGE new"},
    {"edits": ["PAGE text"]},
])
def test_an_artifact_edit_keeps_no_page_text_in_the_transcript(args):
    raw = tool_jobs._redact_tool_args("edit_artifact", json.dumps({"identifier": "a1", "note": "Fix title", **args}))

    kept = json.loads(raw)
    assert "PAGE" not in raw and ("[stored, 8 chars]" in raw or "[stored, 9 chars]" in raw)
    assert (kept["identifier"], kept["note"]) == ("a1", "Fix title")


@pytest.mark.parametrize("name", ["get_command_output", "kill_command"])
def test_blank_job_tool_arguments_keep_the_corrective_message(ssh_host, name):
    async def execute(name, arguments, **kw):
        return await workspace.execute(name, arguments, user_id=ssh_host.uid, bound_host_id=ssh_host.host_id,
                                       bound_cwd=ssh_host.root)

    blank = {"id": "c0", "type": "function", "function": {"name": name, "arguments": "  "}}
    _, [result] = one_round(ssh_host, [blank], execute)

    assert "arguments must be a complete JSON object" in result
