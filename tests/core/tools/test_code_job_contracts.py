"""Job ownership across run_code moves, with a fake kernel and workers."""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import agents, chat_runs, chat_store, code_mode, command_render, tool_stats, workspace
from tests.core.tools.test_code_mode_fixes import FakeKernel, Recorder, msg


@pytest.mark.parametrize("abort", [False, True])
def test_end_during_move_stops_pre_move_calls_and_queued_writes(abort):
    async def go():
        runner = Recorder(hold=["first"])
        one = code_mode._Run(FakeKernel(), call=runner, paused=lambda: False, owner=())
        for n, path in enumerate(("first", "queued"), 1):
            one.on_call(msg(n, "write_file", {"path": path, "content": "x"}))
        tasks = list(one.tasks)
        bg = code_mode.Background(call=Recorder(), launch=AsyncMock())

        def end():
            assert one.detached and runner.started == ["first"]
            if abort:
                one.crashed.append(RuntimeError("checkpoint failed"))
                one.abort.set()
            else:
                one.settle({"ok": True, "value": "finished"})

        asyncio.get_running_loop().call_soon(end)
        move = code_mode._detach(one, "code", {"description": "Move"}, bg, "", 1)
        if abort:
            with pytest.raises(RuntimeError, match="checkpoint failed"):
                await asyncio.wait_for(move, 2)
        else:
            text, trace = await asyncio.wait_for(move, 2)
            assert trace["status"] == "done" and "2 calls were still running" in text
        bg.launch.assert_not_awaited()
        assert not one.detached and not one.tasks and not one.open
        assert runner.started == ["first"] and not bg.call.calls
        assert all(t.cancelled() and t.cancelling() == 1 for t in tasks)

    asyncio.run(go())


def test_change_unblocked_as_snippet_ends_never_starts():
    async def go():
        async def call(name, args):
            started.append(args["path"])
            one.settle({"ok": True, "value": "finished"})
            return "saved", {"status": "done"}

        started = []
        one = code_mode._Run(FakeKernel(), call=call, paused=lambda: False, owner=())
        one.on_call(msg(1, "write_file", {"path": "first", "content": "x"}))
        one.on_call(msg(2, "write_file", {"path": "queued", "content": "x"}))
        await asyncio.gather(*one.tasks)
        await one.wind_down()
        assert started == ["first"]

    asyncio.run(go())


@pytest.mark.parametrize("mode", ["foreground", "background", "promoted"])
def test_stopping_a_nested_spawn_stops_only_a_foreground_worker(monkeypatch, mode):
    async def go():
        worker = asyncio.get_running_loop().create_future()
        started = asyncio.Event()
        child = {"id": "child", "status": "running", "request": {"agent": {"background": mode == "background"}}}

        async def start(request, user, row):
            started.set()
            if mode == "background":
                await asyncio.Future()  # cancellation during startup, after admission
            return worker

        async def cancel(user_id, child_id, *, tree):
            assert (user_id, child_id, tree) == (1, "child", False)
            worker.cancel()

        async def call(name, args):
            return await agents.spawn(user={"id": 1}, request=None, parent_run_id="parent", thread_id=1,
                                      arguments=json.dumps(args), gate=SimpleNamespace(scope="code"))

        monkeypatch.setattr(chat_store, "get_run", lambda uid, key, **kw: child if key == "child" else {"thread_id": 1})
        monkeypatch.setattr(chat_store, "start_child_run", lambda **kw: child)
        monkeypatch.setattr(chat_store, "list_thread_agents", lambda *args: [])
        monkeypatch.setattr(chat_runs, "start", start)
        monkeypatch.setattr(chat_runs, "cancel_wait", cancel)
        one = code_mode._Run(FakeKernel(), call=call, paused=lambda: False, owner=())
        one.on_call(msg(1, "spawn_subagent", {"description": "Check", "prompt": "check", "background": mode == "background"}))
        await asyncio.wait_for(started.wait(), 2)
        if mode == "promoted":
            child["request"]["agent"]["background"] = True
        await one.wind_down()
        assert worker.cancelled() == (mode == "foreground")

    asyncio.run(go())


def test_timeouts_under_1000_are_seconds_as_for_run_terminal_command():
    values = (1, 10, 300, 999, 1000, 1001, 700_000, "30", "30.5")
    assert [code_mode._timeout_ms(n) for n in values] == [1000, 10_000, 300_000, 600_000, 1000, 1001, 600_000, 30_000, 30_000]
    assert {code_mode._timeout_ms(n) for n in (None, "", 0, -1, "soon", float("inf"))} == {code_mode.DEFAULT_TIMEOUT_MS}
    assert [workspace._command_timeouts({"timeout": n}, False)[1] for n in values] == [code_mode._timeout_ms(n) for n in values]


@pytest.mark.parametrize("out", ["", "  building\n", "x" * 1500 + "\n"])
def test_running_command_returns_only_raw_tail_and_job_id(out):
    text, trace = command_render.render({"id": "job", "host": "box", "status": "running", "out": out})
    trace["id"] = "row"
    assert code_mode._value("run_terminal_command", text, trace) == {
        "status": "running", "id": "job", "exit_code": None, "output": out[-command_render.RUNNING_TAIL_CHARS:]}


def test_unclosed_rg_group_suggests_a_literal_search():
    error = code_mode._call_error("grep", {"pattern": "fn("}, "regex parse error:\n    fn(\nerror: unclosed group")
    assert "literal:true" in error.splitlines()[0] and "error: unclosed group" in error


@pytest.mark.parametrize("cut", [False, True])
def test_pre_move_call_drains_and_background_result_records_size_and_cut(monkeypatch, cut):
    recorded = []
    monkeypatch.setattr(tool_stats, "record", lambda name, trace, **kw: recorded.append((kw["phase"], dict(trace))))

    async def go():
        runner = Recorder()
        one = code_mode._Run(FakeKernel(), call=runner, paused=lambda: False, owner=())
        one.on_call(msg(1, "read_file", {"path": "first"}))
        bg = code_mode.Background(call=Recorder(), launch=AsyncMock(return_value="job"))
        _, trace = await code_mode._detach(one, "code", {"description": "Move"}, bg, "", 1)
        assert trace["job_id"] == "job" and runner.started == ["first"] and not one.tasks
        one.settle({"ok": True, "value": "short", "full": "longer" if cut else None})
        text, ok = await bg.launch.await_args.args[1]()
        assert ok and not one.k.runs
        [(phase, final)] = recorded
        assert phase == "code_bg" and final["output_chars"] == len(text) and final["truncated"] is cut

    asyncio.run(go())
