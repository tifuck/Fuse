"""Tool stats from real tool rounds (app/tool_stats.py): every call a turn or a
run_code snippet makes is counted once, with the outcome it really had, on
the fake SSH host (in-memory files, scripted shell, nothing executed). A
command that ended in the foreground is ok or exit, never 'moved'; a failed
call is counted and its detail logged in tool_failures."""
import asyncio
import json

import pytest

from app import agent_catalog, chat_tools, db, tool_stats
from app.chat_generation import tool_runner
from tests.core.helpers import fake_provider, run_async, run_turn, text_frames
from tests.core.tools._support import make_project, new_thread
from tests.core.tools.test_code_mode import _Connected, code_call, project_thread


@pytest.fixture(autouse=True)
def _no_earlier_counts(fresh_db):
    """Counts an earlier test left in memory would land in this test's table."""
    tool_stats.flush()
    db.execute("DELETE FROM tool_call_stats")


def counted():
    """{(tool, phase, status, kind, sig): calls} of everything counted so far, notes aside."""
    tool_stats.flush()
    rows = db.fetchall("SELECT tool, phase, status, kind, sig, SUM(calls) AS n FROM tool_call_stats "
                       "WHERE status<>'note' GROUP BY tool, phase, status, kind, sig")
    return {(r["tool"], r["phase"], r["status"], r["kind"], r["sig"]): int(r["n"]) for r in rows}


async def direct_round(h, calls, thread_id=None):
    """One tool round of direct calls through the real runner and tools on the fake host; returns its chat's id."""
    if thread_id is None:
        make_project(h.uid, h.host_id, h.root)
        _, thread_id = new_thread(h.uid)
    calls = [{"id": f"call-{i}", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}
             for i, (name, args) in enumerate(calls)]
    async for _ in tool_runner.run_tools(
            calls, user_id=h.uid, allowed_urls=set(), request=_Connected(), completion_i=0, budgets={},
            thread_id=thread_id, loaded=list(agent_catalog.WORKSPACE_NAMES), execute_tool=chat_tools.execute_tool,
            session={"coding": True, "bound_host_id": h.host_id, "bound_cwd": h.root, "run_id": "stats-round"}):
        pass
    return thread_id


def test_each_call_a_snippet_makes_is_counted_once_with_its_real_outcome(ssh_host):
    ssh_host.fs.write(f"{ssh_host.root}/a.txt", "alpha\n")
    ssh_host.shell.on("make check", out="checks ok\n")
    ssh_host.shell.on("make lint", out="lint failed\n", code=2)
    # A search that found nothing exits 1: no failure.
    ssh_host.shell.on("grep -rn TODO src", code=1)
    code = """
await read_file("a.txt");
try { await read_file("missing.txt"); } catch (e) {}
await sh("make check");
const lint = await run_terminal_command({command: "make lint"});
const todo = await run_terminal_command({command: "grep -rn TODO src"});
return [lint.exit_code, todo.exit_code];"""

    async def body():
        with fake_provider(code_call(code), text_frames("Lint fails.")):
            _, run = await run_turn(ssh_host.uid, "check the project", thread=project_thread(ssh_host))
        return run

    assert run_async(body())["status"] == "completed"
    stats = counted()
    [missing] = [key for key in stats if key[:3] == ("read_file", "code", "error")]
    assert missing[3] == "not_found"
    assert stats == {
        ("run_code", "", "ok", "", ""): 1,
        ("read_file", "code", "ok", "", ""): 1,
        missing: 1,
        ("run_terminal_command", "code", "ok", "", ""): 2,
        ("run_terminal_command", "code", "exit", "2", "make"): 1,
    }
    # The failure's detail is logged beside its count.
    [row] = db.fetchall("SELECT phase, error_kind FROM tool_failures WHERE tool_name='read_file'")
    assert (row["phase"], row["error_kind"]) == ("code", "not_found")


@pytest.fixture
def late_row(monkeypatch):
    """A job's final row write lands after its result reached the caller, as on a busy server."""
    from app import command_jobs

    persist = command_jobs._persist_terminal

    async def late(rec, **kwargs):
        await asyncio.sleep(0.05)
        await persist(rec, **kwargs)

    monkeypatch.setattr(command_jobs, "_persist_terminal", late)


def test_a_foreground_command_whose_row_is_not_written_yet_is_ok_or_exit_not_moved(ssh_host, late_row):
    """The stale 'running' row must not make a finished command a moved call."""
    ssh_host.shell.on("make test", out="1 failed\n", code=1)
    ssh_host.shell.on("make build", out="built\n")
    # A failed call holds back the rest of its round: the one that exits non-zero goes last.
    run_async(direct_round(ssh_host, [("run_terminal_command", {"command": "make build"}),
                                      ("run_terminal_command", {"command": "make test"})]))
    assert counted() == {("run_terminal_command", "", "exit", "1", "make"): 1,
                         ("run_terminal_command", "", "ok", "", ""): 1}


def test_a_command_that_goes_on_in_the_background_is_moved_and_its_end_is_a_job(ssh_host):
    from app import command_jobs

    reply = ssh_host.shell.on("make deploy", hold=True)

    async def body():
        await direct_round(ssh_host, [("run_terminal_command", {"command": "make deploy", "background": True})])
        moved = counted()
        reply.release(code=1)
        for rec in list(command_jobs._live.values()):
            await asyncio.wait_for(asyncio.shield(rec["future"]), 5)
        return moved

    assert run_async(body()) == {("run_terminal_command", "", "moved", "", ""): 1}
    assert counted() == {("run_terminal_command", "", "moved", "", ""): 1,
                         ("run_terminal_command", "job", "exit", "1", "make"): 1}


def test_joining_a_command_that_just_ended_is_counted_as_ok_not_moved(ssh_host, late_row):
    from app import command_jobs

    reply = ssh_host.shell.on("make deploy", hold=True)

    async def body():
        thread_id = await direct_round(ssh_host, [("run_terminal_command", {"command": "make deploy", "background": True})])
        [job_id] = list(command_jobs._live)
        reply.release(code=0)
        await direct_round(ssh_host, [("get_command_output", {"id": job_id})], thread_id)

    run_async(body())
    stats = counted()
    assert stats[("get_command_output", "", "ok", "", "")] == 1
    assert not [key for key in stats if key[0] == "get_command_output" and key[2] != "ok"]
