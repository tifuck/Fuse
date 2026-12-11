"""Hardening tests for run_code worker, REPL lifecycle, gating, and telemetry.

Covers cross-snippet helper state routing, nested/array promise settlement,
replaceLines CRLF expect, sh background-move classification, outcome caps,
badAwait/quoted guards, safe cd && search and robocopy exits, subagent REPL
grace period, cap refusal reporting, duplicate-const hint, and runner stats.
"""
import asyncio
import json

import pytest

from app import code_mode, tool_stats
from app.chat_generation import tool_runner
from tests.core.helpers import quick_user
from tests.core.tools._support import new_thread
from tests.core.tools.test_code_mode import Runner, run_code, value_of
from tests.core.tools.test_code_mode_repl import command_answer, count_in, runs


def test_reused_helper_from_earlier_run_routes_logs_and_last_calls_to_caller():
    def answer(name, args):
        if args.get("path") == "bad.txt":
            return "From host box:\nNo such file", {"name": name, "status": "error", "host": "box"}
        return f"From host box:\nbody:{args.get('path')}", {"name": name, "status": "done", "host": "box"}

    runner = Runner(answer)

    async def go():
        k = ("u_helper", 1, "")
        r1, _ = await code_mode.run(json.dumps({
            "code": "const show = (x) => log('L:' + x);\nconst grab = (p) => read_file(p);\n1",
            "description": "Define",
        }), call=runner, kernel=k)
        r2, t2 = await code_mode.run(json.dumps({
            "code": "show('from-run2');\nconst a = await grab('good.txt');\nawait grab('bad.txt');\na",
            "description": "Use",
        }), call=runner, kernel=k)
        r3, t3 = await code_mode.run(json.dumps({
            "code": "show('run3');\n[typeof lastCalls, lastCalls && lastCalls.length, lastCalls && lastCalls[0].value]",
            "description": "Inspect",
        }), call=runner, kernel=k)
        return r1, (r2, t2), (r3, t3)

    _, (r2, t2), (r3, t3) = asyncio.run(go())
    assert t2["status"] == "error"
    assert "L:from-run2" in r2
    assert "kept in lastCalls" in r2
    assert t3["status"] == "done" and "L:run3" in r3
    assert json.loads(value_of(r3)) == ["object", 1, "body:good.txt"]


def test_returned_arrays_and_nested_objects_await_promises_and_flag_deep_ones():
    runner = Runner(command_answer(0, "ok"))
    out = runs(
        "[read_file('a'), $`echo hi`]",
        "({nested: {a: read_file('a'), b: $`echo hi`}})",
        runner=runner,
    )
    assert json.loads(out[0]) == ["ok", "ok"]
    assert json.loads(out[1]) == {"nested": {"a": "ok", "b": "ok"}}
    deep_text, deep_trace = run_code("({a: {b: {c: read_file('a')}}})", runner)
    assert deep_trace["status"] == "done"
    assert "[object Promise]" in deep_text and "turned a promise into text" in deep_text


def test_replace_lines_expect_matches_crlf_files():
    files = {"win.txt": "alpha\r\nbeta\r\ngamma\r\n"}

    def answer(name, args):
        if name == "read_file":
            return f"From host win:\n{files[args['path']]}", {"name": name, "status": "done", "host": "win"}
        if name == "search_replace":
            body = files[args["path"]]
            assert args["old_string"] in body
            files[args["path"]] = body.replace(args["old_string"], args["new_string"], 1)
            return "From host win:\nupdated win.txt (1 replacement)", {"name": name, "status": "done", "host": "win"}
        return "ok", {"name": name, "status": "done"}

    text, trace = run_code(
        'await replaceLines("win.txt", 1, 2, "ALPHA\\nBETA", {expect: "alpha\\nbeta"})',
        Runner(answer),
    )
    assert trace["status"] == "done", text
    assert files["win.txt"] == "ALPHA\r\nBETA\r\ngamma\r\n"


def test_sh_background_move_throws_for_tagged_template_and_sets_command_moved_sig(fresh_db):
    calls = {"n": 0}

    def answer(name, args):
        calls["n"] += 1
        if calls["n"] == 1:
            return "status: done\nexit_code: 1\n\nfirst failed", {"name": name, "status": "done", "exit_code": 1}
        return "status: running\nid: job99\n\nstill going", {"name": name, "status": "running", "id": "job99"}

    code = "await sh('pytest').nothrow();\nawait sh`make build`"
    text, trace = run_code(code, Runner(answer))
    assert trace["status"] == "error" and trace["kind"] == "command_failed"
    assert trace["stats_kind"] == "command_moved"
    assert trace["sig"] == "moved make"
    assert "moved to the background as job99" in text


def test_unstarted_shells_and_unhandled_failures_are_capped_with_real_total():
    runner = Runner()
    text, trace = run_code("for (let i = 0; i < 80; i++) $`echo ${i}`;\n1", runner)
    assert trace["status"] == "done"
    assert "Shell commands built with $ that were never awaited and did not run (80):" in text
    assert "and 70 more" in text


def test_bad_await_rejects_plain_template_shell_methods_and_quoted_guards_undefined_or_promise():
    runner = Runner()
    t1, tr1 = run_code("await `grep foo bar`.nothrow()", runner)
    assert tr1["status"] == "error" and "put $ before the backtick" in t1 and runner.calls == []

    t2, tr2 = run_code("let x;\nawait $`echo ${x}`", runner)
    assert tr2["status"] == "error" and "undefined" in t2 and runner.calls == []

    t3, tr3 = run_code("const p = read_file('a');\nawait $`echo ${p}`", runner)
    assert tr3["status"] == "error" and "unawaited Promise" in t3
    assert all(name != "run_terminal_command" for name, _ in runner.calls)


def test_used_walker_skips_labels_and_class_methods(monkeypatch):
    noted = []
    monkeypatch.setattr(tool_stats, "note", lambda name, kind, **kw: noted.append(kind))
    runs(
        "const loop = 1; const render = 2; 1",
        "loop: for (let i = 0; i < 1; i++) { break loop; }\nclass Box { render() { return 1; } }\nnew Box().render()",
        runner=Runner(),
    )
    assert "reuse" not in noted


def test_safe_cd_grep_and_robocopy_exit_codes_are_no_failure():
    def answer(name, args):
        cmd = args["command"]
        if "missing_dir" in cmd:
            return "status: done\nexit_code: 1\n\nbash: cd: missing_dir: No such file or directory", {
                "name": name, "status": "done", "exit_code": 1}
        if "robocopy" in cmd:
            code = 8 if "fail" in cmd else 3
            return f"status: done\nexit_code: {code}\n\ncopied", {"name": name, "status": "done", "exit_code": code}
        return "status: done\nexit_code: 1\n\n", {"name": name, "status": "done", "exit_code": 1}

    out = runs(
        "await sh('cd src && grep -rn needle .')",
        "let m; try { await sh('cd missing_dir && grep -rn needle .'); m = 'ok'; } catch (e) { m = 'threw'; } m",
        "const r = await $`robocopy src dst`; [r.exitCode, r.note.includes('robocopy')]",
        "let m2; try { await $`robocopy fail dst`; m2 = 'ok'; } catch (e) { m2 = 'threw'; } m2",
        runner=Runner(answer),
    )
    assert out[0] == ""
    assert out[1] == "threw"
    assert json.loads(out[2]) == [3, True]
    assert out[3] == "threw"
    assert code_mode.no_match("cd src && grep x f", 1, "")
    assert not code_mode.no_match("cd bad && grep x f", 1, "bash: cd: bad: No such file or directory")
    assert code_mode.no_match("robocopy a b", 3, "")
    assert not code_mode.no_match("robocopy a b", 8, "")


def test_subagent_repl_stays_warm_for_quick_resume_and_evicts_first_under_pressure(monkeypatch):
    monkeypatch.setattr(code_mode, "SUBAGENT_IDLE_S", 180)
    monkeypatch.setattr(code_mode, "KERNELS_PER_USER", 2)

    async def go():
        a1 = await count_in(("u_sub", 1, "agent:r1"))
        code_mode.release_agent("r1")
        assert ("u_sub", 1, "agent:r1") in code_mode._pool
        assert code_mode._pool[("u_sub", 1, "agent:r1")].closing is True
        # Quick resume reuses the warm REPL and clears closing.
        a2 = await count_in(("u_sub", 1, "agent:r1"))
        still_warm = not code_mode._pool[("u_sub", 1, "agent:r1")].closing
        # Release again, then fill the user's slots: closing subagent yields immediately.
        code_mode.release_agent("r1")
        await count_in(("u_sub", 1, ""))
        await count_in(("u_sub", 2, ""))
        evicted = ("u_sub", 1, "agent:r1") not in code_mode._pool
        return a1, a2, still_warm, evicted

    a1, a2, still_warm, evicted = asyncio.run(go())
    assert a1.startswith("1") and a2.startswith("2") and "restarted" not in a2
    assert still_warm and evicted


def test_over_call_cap_is_reported_in_notes_and_counted_once_with_total(fresh_db, monkeypatch):
    monkeypatch.setattr(code_mode, "MAX_CALLS", 3)
    # Counts other tests left unflushed in this worker would join the same issue.
    monkeypatch.setattr(tool_stats, "_pending", {})
    text, trace = asyncio.run(code_mode.run(
        json.dumps({"code": "for (let i = 0; i < 6; i++) { try { await read_file('a'); } catch (e) {} }\n'ok'",
                    "description": "Cap"}),
        call=Runner(),
        model="cap-model",
    ))
    assert trace["status"] == "done"
    assert "3 calls were refused past the 3-call limit" in text
    issues = [i for i in tool_stats.summary(hours=1)["issues"] if i["kind"] == "over_call_cap" and "cap-model" in i["models"]]
    assert len(issues) == 1 and issues[0]["n"] == 3


def test_duplicate_const_gets_targeted_hint():
    text, trace = run_code("const a = 1;\nconst a = 2;\na", Runner())
    assert trace["status"] == "error"
    assert "`a` is declared twice in this snippet" in text


def test_hung_parse_on_background_true_reports_parse_window_not_timeout(monkeypatch):
    monkeypatch.setattr(code_mode, "PARSE_S", 1)

    async def fake_launch(desc, finish):
        return "j1"

    async def go():
        bg = code_mode.Background(call=Runner(), launch=fake_launch)
        return await code_mode.run(
            json.dumps({"code": "while (true) {}", "description": "Spin", "background": True}),
            call=Runner(),
            kernel=("u_spin", 1, ""),
            background=bg,
        )

    text, trace = asyncio.run(go())
    assert trace["status"] == "error" and trace["kind"] == "timeout"
    assert "for 1 s without awaiting anything" in text


def test_child_read_ui_clipping_does_not_mark_tool_stats_truncated(fresh_db, monkeypatch):
    uid = quick_user()
    _, tid = new_thread(uid)
    big = "x" * 3000

    async def fake_exec(name, arguments, **kw):
        if name == "read_file":
            return f"From host box:\n{big}", {"name": "read_file", "status": "done", "host": "box", "path": "a.txt"}
        return "ok", {"name": name, "status": "done"}

    class FakeReq:
        async def is_disconnected(self):
            return False

    async def go():
        calls = [{"id": "c1", "function": {"name": "run_code", "arguments": json.dumps({
            "code": "(await read_file('a.txt')).length", "description": "Read big"})}}]
        jobs = None
        async for item in tool_runner.run_tools(
            calls, user_id=uid, allowed_urls=set(), request=FakeReq(), completion_i=0, budgets={},
            thread_id=tid, coding=True, execute_tool=fake_exec, diag={"model": "trunc-model"},
        ):
            if isinstance(item, list):
                jobs = item
        return jobs

    jobs = asyncio.run(go())
    read_job = next(j for j in jobs if j.name == "read_file")
    # UI row stays clipped and marked truncated; tool_call_stats records actual tool truncation (0).
    assert read_job.trace["truncated"] is True
    tool_stats.flush()
    from app import db
    row = db.fetchone(
        "SELECT SUM(calls) AS n, SUM(truncated) AS tr FROM tool_call_stats WHERE model='trunc-model' AND tool='read_file'"
    )
    assert int(row["n"]) == 1 and int(row["tr"]) == 0
