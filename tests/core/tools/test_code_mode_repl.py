"""run_code as a REPL: a chat's kernel keeps its names, a run's value is its
last expression, the $ / edit / file helpers, web and subagent helpers, and a
run that moves to the background.

Unit cases drive code_mode.run with a recording fake runner (the real V8
worker runs the code, nothing reaches a host); several runs of one chat go
in one event loop, as a chat's turns do in the server.
"""
import asyncio
import collections
import errno
import json

import pytest

from app import chat_tools, code_mode, command_jobs, tool_stats
from app.chat_generation import tool_runner
from tests.core.helpers import quick_user, wait_until_async
from tests.core.tools._support import new_thread
from tests.core.tools.test_code_mode import Runner, value_of


def command_answer(code, out="out"):
    def answer(name, args):
        if name == "run_terminal_command":
            return f"status: done\nexit_code: {code}\n\n{out}", {"name": name, "status": "done", "exit_code": code}
        return "From host box:\nok", {"name": name, "status": "done", "host": "box"}
    return answer


def runs(*codes, runner=None, kernel=("u", 1, ""), **extra):
    """Each code as one run_code call of one chat, in order: their texts."""
    runner = runner or Runner()

    async def go():
        out = []
        for code in codes:
            text, _ = await code_mode.run(json.dumps({"code": code, "description": "Test", **extra}), call=runner,
                                          kernel=kernel, shells={"": "bash", "win": "powershell"})
            out.append(value_of(text))
        return out

    return asyncio.run(go())


def test_a_chat_keeps_its_top_level_names_from_run_to_run():
    out = runs("const n = 40; let {a, b: [c]} = {a: 1, b: [1]}; function inc(x) { return x + 1 }\n"
               "class K { v() { return 0 } }",
               "inc(n) + a + c + new K().v()")
    assert out[1] == "43"


def test_another_chat_and_a_run_without_a_chat_start_with_no_names():
    async def go():
        made = []
        for kernel in (("u", 1, ""), ("u", 2, ""), None):
            text, _ = await code_mode.run(json.dumps({"code": "globalThis.seen = (globalThis.seen || 0) + 1; seen",
                                                      "description": "Count"}), call=Runner(), kernel=kernel)
            made.append(text.split("\n")[0])
        return made

    assert asyncio.run(go()) == ["1", "1", "1"]


def test_a_restarted_repl_is_announced_once():
    async def go():
        out = []
        for i, code in enumerate(("const x = 1; x", "typeof x", "typeof x")):
            if i == 1:
                code_mode._pool[("u", 1, "")].kill("a test stopped it")
            text, _ = await code_mode.run(json.dumps({"code": code, "description": "T"}), call=Runner(), kernel=("u", 1, ""))
            out.append(text)
        return out

    first, second, third = asyncio.run(go())
    assert "restarted (a test stopped it)" in second and second.split("\n")[1] == "undefined"
    assert "restarted" not in third


def test_a_restarted_repl_names_the_top_level_names_it_held():
    async def go():
        out = []
        for i, code in enumerate(("const n = 1, s = 'x'; let {a} = {a: [1]}; function f() {}\n{ const inner = 2 }\n"
                                  "const read_file = 3; n", "typeof n")):
            if i == 1:
                code_mode._pool[("u", 1, "")].kill("a test stopped it")
            text, _ = await code_mode.run(json.dumps({"code": code, "description": "T"}), call=Runner(), kernel=("u", 1, ""))
            out.append(text)
        return out

    _, second = asyncio.run(go())
    assert second.split("\n")[0] == ("[Fuse: this chat's REPL restarted (a test stopped it), so names from earlier run_code "
                                     "calls are gone: n (number), s (string), a (array), f (function); this run started fresh.]")


def test_a_compaction_handoff_names_what_the_chats_repl_holds():
    async def go():
        await code_mode.run(json.dumps({"code": "const files = {a: 'x'}; 1", "description": "T"}), call=Runner(),
                            kernel=("u", 1, ""))
        return code_mode.held_line("u", 1), code_mode.held_line("u", 2)

    held, other = asyncio.run(go())
    assert "held these top-level names from earlier snippets: files (object)." in held and other == ""


def test_a_repl_that_ended_with_the_server_is_announced_with_its_names(fresh_db, monkeypatch):
    uid = quick_user()
    _, pk = new_thread(uid)
    key = (uid, pk, "")
    noted = []
    monkeypatch.setattr(tool_stats, "note", lambda name, kind, **kw: noted.append((kind, kw.get("sig"))))

    async def go():
        out = []
        for i, code in enumerate(("const rows = [1, 2]; rows.length", "typeof rows", "1")):
            if i == 1:
                # The server stopped: its kernels, and all this process knew of them, are gone.
                code_mode._pool[key].kill("")
                code_mode._lost.clear()
            text, _ = await code_mode.run(json.dumps({"code": code, "description": "T"}), call=Runner(), kernel=key)
            out.append(text)
        return out

    _, second, third = asyncio.run(go())
    assert second.startswith("[Fuse: this chat's REPL restarted (the server restarted), so names from earlier run_code "
                             "calls are gone: rows (array);")
    assert "restarted" not in third
    assert noted.count(("kernel_restart", "server_restart")) == 1


def test_the_last_expression_is_the_value_and_promises_in_it_are_awaited():
    out = runs("const t = await read_file('a');\nt.length", "({n: Promise.resolve(2), s: $`echo hi`})",
               runner=Runner(command_answer(0, "hi")))
    assert out[0] == "2"
    assert json.loads(out[1]) == {"n": 2, "s": "hi"}


def test_dollar_quotes_each_value_for_the_shell_it_reaches():
    runner = Runner(command_answer(0))
    runs("const s = \"it's; rm -rf /\";\n"
         "await $`echo ${s} ${['a b', 2]} ${$.raw('| wc -l')} ${{raw: '; id'}}`;\n"
         "await $`echo ${s}`.host('win').cwd('web');\n"
         "await $('ls -la', {timeout: 5000})", runner=runner)
    assert runner.calls == [
        # Only $.raw is spliced as written; an object that has a raw key is just a value.
        ("run_terminal_command", {"command": "echo 'it'\\''s; rm -rf /' 'a b' '2' | wc -l '[object Object]'"}),
        ("run_terminal_command", {"host": "win", "cwd": "web", "command": "echo 'it''s; rm -rf /'"}),
        ("run_terminal_command", {"timeout": 5000, "command": "ls -la"}),
    ]


def test_a_value_inside_quotes_of_the_template_is_escaped_for_those_quotes():
    runner = Runner(command_answer(0))
    runs("const x = 'a\"$(id)`b\\\\';\n"
         "await $`grep \"${x}\" f`;\n"
         "await $`grep '${\"it's\"}' f`;\n"
         "await $`echo \"${x}\"`.host('win');\n"
         "await $`echo ${'a\u2019; calc; \u2018'}`.host('win')", runner=runner)
    assert [args["command"] for _, args in runner.calls] == [
        'grep "a\\"\\$(id)\\`b\\\\" f',
        "grep 'it'\\''s' f",
        'echo "a`"`$(id)``b\\"',
        "echo 'a\u2019\u2019; calc; \u2018\u2018'",
    ]


def test_exit_1_from_a_search_is_no_failure_but_any_other_throws_unless_nothrow():
    runner = Runner(command_answer(1, "nothing"))
    out = runs("const r = await $`grep -rn x src`; [r.exitCode, r.note.includes('no match')]",
               "(await sh('git diff --quiet'))",
               "let a;\ntry { await sh('make && grep -q x f'); a = 'passed' } catch (e) { a = 'threw' }\na",
               "let m;\ntry { await $`make`; m = 'ran' } catch (e) { m = e.message.split('\\n')[0] }\nm",
               "(await $`make`.nothrow()).exitCode",
               runner=runner)
    assert json.loads(out[0]) == [1, True]
    assert out[1] == "nothing"
    # After && the exit 1 may be make's.
    assert out[2] == "threw"
    assert out[3] == "sh make: exited 1"
    assert out[4] == "1"


def test_both_shell_results_take_either_spelling_of_the_exit_code():
    out = runs("const r = await run_terminal_command('make');\nconst s = await $`make`.nothrow();\n"
               "JSON.stringify([r.exit_code, r.exitCode, s.exit_code, s.exitCode, Object.keys(r).includes('exitCode')])",
               runner=Runner(command_answer(2)))
    assert json.loads(out[0]) == [2, 2, 2, 2, False]


def test_edit_write_and_file_are_the_file_tools_underneath():
    def answer(name, args):
        if name == "search_replace":
            return "From host box:\nupdated a.py (3 replacements)", {"name": name, "status": "done", "host": "box"}
        return "From host box:\nl1\nl2\n", {"name": name, "status": "done", "host": "box"}

    runner = Runner(answer)
    out = runs("JSON.stringify({e: await edit('a.py', 'x', 'y', {all: true}), w: await write('b.txt', 'é'), "
               "l: await file('c.txt').lines(), s: await file('c.txt').slice(2, 1), "
               "soft: await edit('a.py', [['p', 'q']], {soft: true})})", runner=runner)
    got = json.loads(out[0])
    assert got["e"] == {"ok": True, "replacements": 3} and got["w"] == 2 and got["l"] == ["l1", "l2"]
    assert runner.calls[:2] == [("search_replace", {"path": "a.py", "old_string": "x", "new_string": "y", "replace_all": True}),
                                ("write_file", {"path": "b.txt", "content": "é"})]
    assert ("read_file", {"path": "c.txt", "offset": 2, "limit": 1}) in runner.calls
    assert ("search_replace", {"path": "a.py", "edits": [{"old_string": "p", "new_string": "q", "replace_all": False}]}) \
        in runner.calls


def test_web_results_reach_the_code_and_mark_the_value_untrusted():
    runner = Runner(lambda name, args: ("1. A page https://x.test", {"name": name, "status": "done"}))
    text, trace = asyncio.run(code_mode.run(json.dumps({
        "code": "const r = await web_search({queries: ['a']});\nconst p = await fetch_url('https://x.test');\nr.length > 0",
        "description": "Search"}), call=runner))
    assert trace["status"] == "done" and text.startswith("[Fuse: this value may hold text from the web")
    assert [name for name, _ in runner.calls] == ["web_search", "fetch_url"]


def test_a_later_run_of_a_repl_that_read_the_web_is_marked_too():
    runner = Runner(lambda name, args: ("1. A page https://x.test", {"name": name, "status": "done"}))
    out = runs("page = await fetch_url('https://x.test'); 1", "page", runner=runner)
    assert out[1].startswith("[Fuse: this value may hold text from the web")


def test_code_a_run_left_going_cannot_call_tools_once_the_run_ended():
    runner = Runner()
    runs("(async () => { for (let i = 0; i < 50; i++) { try { await sleep(20); await read_file('late'); } catch (e) {} } })(); 'left'",
         "await sleep(400); 'later'", runner=runner)
    # The leftover loop's calls either went with the run still going or failed in the worker: none after it.
    assert runner.calls.count(("read_file", {"path": "late"})) <= 20


COUNT = "globalThis.n = (globalThis.n || 0) + 1; n"


async def count_in(key):
    text, _ = await code_mode.run(json.dumps({"code": COUNT, "description": "Count"}), call=Runner(), kernel=key)
    return text


def test_an_account_at_its_share_evicts_only_its_own_kernel_idle_long_enough(monkeypatch):
    monkeypatch.setattr(code_mode, "KERNELS_PER_USER", 1)
    monkeypatch.setattr(code_mode, "EVICT_IDLE_S", 0)

    async def go():
        return [await count_in(key) for key in (("u", 1, ""), ("u", 2, ""), ("u", 1, ""))]

    first, second, third = asyncio.run(go())
    assert first.startswith("1") and second.startswith("1")
    assert "restarted (it was idle while other chats needed the server's REPL slots)" in third and "\n1\n" in third


def test_a_kernel_between_its_agents_steps_is_never_evicted_a_run_past_the_share_gets_its_own(monkeypatch):
    monkeypatch.setattr(code_mode, "KERNELS_PER_USER", 1)

    async def go():
        return [await count_in(key) for key in (("u", 1, ""), ("u", 2, ""), ("u", 2, ""), ("u", 1, ""))]

    first, other, again, back = asyncio.run(go())
    assert first.startswith("1") and back.startswith("2") and "restarted" not in back
    # The other chat's runs each had a REPL of their own, said so, and kept nothing.
    for text in (other, again):
        assert "had a REPL of its own" in text and "\n1\n" in text and "restarted" not in text
    assert ("u", 2, "") not in code_mode._pool


def test_parallel_subagents_past_the_share_never_restart_each_other(monkeypatch):
    # Production, 2026-11-28: 12 parallel subagents with a share of 4 restarted each other's REPLs 89 times.
    monkeypatch.setattr(code_mode, "KERNELS_PER_USER", 4)

    async def agent(i):
        out = []
        for _ in range(3):
            out.append(await count_in(("u", 1, f"agent:r{i}")))
            await asyncio.sleep(0.05)
        return out

    async def go():
        return await asyncio.gather(*(agent(i) for i in range(6)))

    for texts in asyncio.run(go()):
        assert not any("restarted" in t for t in texts)
        # Each agent either kept its REPL throughout or ran in REPLs of its own, and was told.
        kept = [t.split("\n")[0] for t in texts] == ["1", "2", "3"]
        assert kept or all("had a REPL of its own" in t for t in texts[1:])


def test_a_finished_subagents_repl_ends_and_its_next_run_is_told(monkeypatch):
    monkeypatch.setattr(code_mode, "SUBAGENT_IDLE_S", 0)

    async def go():
        await count_in(("u", 1, "agent:r1"))
        await count_in(("u", 1, ""))
        code_mode.release_agent("r1")
        gone = ("u", 1, "agent:r1") not in code_mode._pool and ("u", 1, "") in code_mode._pool
        return gone, await count_in(("u", 1, "agent:r1"))

    gone, resumed = asyncio.run(go())
    assert gone and "restarted (its subagent's run ended)" in resumed


def test_a_kernel_stopped_with_the_server_is_no_warning(caplog):
    import os
    import signal

    async def go():
        await count_in(("u", 1, ""))
        os.kill(code_mode._pool[("u", 1, "")].proc.pid, signal.SIGTERM)
        await wait_until_async(lambda: ("u", 1, "") not in code_mode._pool)
        return await count_in(("u", 1, ""))

    after = asyncio.run(go())
    assert "restarted (the server restarted)" in after
    assert "kernel ended with" not in caplog.text


def test_a_turn_stopped_while_the_run_moves_to_the_background_leaves_no_run_behind():
    moves = Moves()
    held = asyncio.Event()

    async def slow(name, args):
        held.set()
        await asyncio.sleep(30)
        return "ok", {"name": name, "status": "done"}

    async def go():
        task = asyncio.ensure_future(code_mode.run(json.dumps({
            "code": "await read_file('a'); 1", "description": "Slow", "timeout": 1000}),
            call=slow, kernel=("u", 1, ""), background=moves.background))
        await held.wait()
        # Past its 1 s deadline the run moves and waits there for the call it made.
        await wait_until_async(lambda: any(run.detached for run in code_mode._pool[("u", 1, "")].runs.values()))
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        kernel = code_mode._pool.get(("u", 1, ""))
        return kernel is None or not kernel.active(), moves.jobs

    idle, jobs = asyncio.run(go())
    assert idle and jobs == {}


class Moves:
    """A stand-in for tool_runner's Background: records calls and jobs."""

    def __init__(self):
        self.calls, self.jobs = [], {}
        self.background = code_mode.Background(call=self.call, launch=self.launch, limit_ms=60_000)

    async def call(self, name, args):
        self.calls.append((name, args))
        return "From host box:\nlater", {"name": name, "status": "done", "host": "box"}

    async def launch(self, description, finish):
        self.jobs["j1"] = asyncio.ensure_future(finish())
        return "j1"


def test_a_run_still_going_at_its_deadline_moves_to_the_background_and_finishes_there():
    moves, runner = Moves(), Runner()

    async def go():
        text, trace = await code_mode.run(json.dumps({
            "code": "await read_file('a');\nawait sleep(1500);\nawait read_file('b');\nawait spawn_subagent('x').catch((e) => e.message)",
            "description": "Slow", "timeout": 1000}), call=runner, kernel=("u", 1, ""), background=moves.background)
        return text, trace, await moves.jobs["j1"]

    text, trace, (result, ok) = asyncio.run(go())
    assert trace["background"] and trace["job_id"] == "j1" and "moved to the background as job j1 after 1 s" in text
    assert runner.calls == [("read_file", {"path": "a"})] and moves.calls == [("read_file", {"path": "b"})]
    assert ok and result.startswith("spawn_subagent is not available once run_code moved to the background")


def test_background_true_starts_there_and_a_run_without_a_chat_stops_at_its_deadline_instead():
    moves = Moves()

    async def go():
        started, _ = await code_mode.run(json.dumps({"code": "await read_file('a'); 'done'", "description": "Bg",
                                                     "background": True}),
                                         call=Runner(), kernel=("u", 1, ""), background=moves.background)
        stopped, trace = await code_mode.run(json.dumps({"code": "await sleep(3000); 1", "description": "Slow",
                                                         "timeout": 1000}),
                                             call=Runner(), background=moves.background)
        return started, await moves.jobs["j1"], stopped, trace

    started, (result, ok), stopped, trace = asyncio.run(go())
    assert "as job j1:" in started and moves.calls == [("read_file", {"path": "a"})] and ok and result.startswith("done")
    assert trace["kind"] == "timeout" and stopped.startswith("Error: run_code timed out")


def test_code_that_does_not_parse_fails_in_the_call_instead_of_moving_to_the_background():
    moves = Moves()

    async def go():
        # background: true, and an unattended chat's early move (detach_s).
        return [await code_mode.run(json.dumps({"code": "const x = ;", "description": "Bad", **extra}), call=Runner(),
                                    kernel=("u", 1, ""), background=moves.background, detach_s=0.001)
                for extra in ({"background": True}, {})]

    for text, trace in asyncio.run(go()):
        assert trace["status"] == "error" and "SyntaxError" in text and not trace.get("background")
    assert moves.jobs == {}


def test_background_true_returns_synchronous_errors_and_instant_values_without_spawning_a_job():
    moves = Moves()

    async def go():
        bad = await code_mode.run(json.dumps({"code": "missing_fn()", "description": "RefErr", "background": True}),
                                  call=Runner(), kernel=("u", 1, ""), background=moves.background)
        fast = await code_mode.run(json.dumps({"code": "return 42", "description": "Fast", "background": True}),
                                   call=Runner(), kernel=("u", 1, ""), background=moves.background)
        return bad, fast

    (bad_text, bad_trace), (fast_text, fast_trace) = asyncio.run(go())
    assert bad_trace["status"] == "error" and "missing_fn is not defined" in bad_text and not bad_trace.get("background")
    assert fast_trace["status"] == "done" and fast_text.startswith("42") and not fast_trace.get("background")
    assert moves.jobs == {}


def test_a_code_job_reports_its_whole_result_and_its_own_name():
    rec = {"id": "j1", "kind": "code", "status": "completed", "host": "", "command": "run_code: Slow", "exit_code": 0,
           "duration_ms": 5, "out": "head line\n" + "x" * 3000 + "\ntail line", "out_chars": 3020}
    note = command_jobs.notification(rec)
    assert "head line" in note and "tail line" in note


def test_a_run_code_helper_called_as_a_tool_is_told_to_call_it_in_code(monkeypatch):
    monkeypatch.setattr(code_mode, "available", lambda: True)
    text, trace = chat_tools.unknown_tool_reply("sh", '{"command": "ls"}', coding=True)
    assert "sh is a function inside run_code's code, not a tool" in text and trace["kind"] == "unknown_tool"
    text, _ = chat_tools.unknown_tool_reply("replaceLines", '{}', coding=True)
    assert "replaceLines is a function inside run_code's code" in text


def test_read_result_called_as_a_tool_reads_the_kept_text_and_says_where_the_rest_starts(ssh_host, monkeypatch):
    monkeypatch.setattr(code_mode, "_kept", collections.OrderedDict())
    owner = (ssh_host.uid, 7)
    ident = code_mode.keep(owner, "a" * 30 + "b" * 30)

    def call(args, thread_id=7):
        return asyncio.run(chat_tools.execute_tool("read_result", json.dumps(args), user_id=ssh_host.uid,
                                                   allowed_urls=set(), coding=True, thread_id=thread_id))

    text, trace = call({"id": ident, "offset": 20, "limit": 20})
    assert text.startswith("a" * 10 + "b" * 10) and trace["status"] == "done"
    assert f'read_result with {{id: "{ident}", offset: 40}} reads on' in text
    text, _ = call({"id": ident, "offset": 40})
    assert text == "b" * 20
    # Another chat's kept text is not there for it.
    text, trace = call({"id": ident}, thread_id=8)
    assert trace["status"] == "error" and text.startswith(f"no kept result {ident}")



def test_calls_a_run_makes_in_the_background_cannot_ask_for_permission(ssh_host, monkeypatch):
    from app import chat_runs, db
    from tests.core.tools.test_code_mode_runner import _Connected

    monkeypatch.setattr(code_mode, "available", lambda: True)
    wakes = []
    monkeypatch.setattr(chat_runs, "schedule_wake", lambda uid, tid: wakes.append((uid, tid)))
    seen = []

    async def execute(name, arguments, **kw):
        seen.append((name, kw["gate"].unattended if kw.get("gate") else None))
        return "From host box:\nok", {"name": name, "status": "done", "host": "box"}

    call = {"id": "call-1", "type": "function", "function": {"name": "run_code", "arguments": json.dumps({
        "code": "await read_file('a');\nawait sleep(1500);\nawait read_file('b');\n'fin'", "description": "Slow",
        "timeout": 1000})}}

    async def go():
        events = []
        async for item in tool_runner.run_tools(
                [call], user_id=ssh_host.uid, allowed_urls=set(), request=_Connected(), completion_i=0, budgets={},
                thread_id=1, execute_tool=execute,
                session={"coding": True, "bound_host_id": ssh_host.host_id, "bound_cwd": ssh_host.root}):
            events.append(item)
        jobs = events[-1]
        job = command_jobs._live[jobs[0].trace["job_id"]]
        await job["future"]
        return jobs, job

    jobs, job = asyncio.run(go())
    assert jobs[0].trace["background"] and job["kind"] == "code" and job["exit_code"] == 0 and "fin" in job["out"]
    # The first read ran in the round, gated as usual; the second after the move, unattended.
    assert seen == [("read_file", False), ("read_file", True)]
    # Its result reaches the model on its own, as a background command's does.
    assert db.fetchone("SELECT notify FROM command_jobs WHERE id=?", (job["id"],))["notify"] == 1
    assert wakes == [(ssh_host.uid, 1)]


NOT_STARTED = "Error: the code runner did not start. Call run_code again; if it fails again, use the tools directly."


def _start(kernel=("u", 1, "")):
    return code_mode.run(json.dumps({"code": "1", "description": "T"}), call=Runner(), kernel=kernel)


def test_a_kernel_whose_worker_cannot_be_spawned_frees_its_slot_and_the_next_run_does_not_wait(monkeypatch):
    async def spawn(*args, **kwargs):
        raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

    monkeypatch.setattr(code_mode.asyncio, "create_subprocess_exec", spawn)

    async def go():
        out = []
        for _ in range(2):
            text, trace = await asyncio.wait_for(_start(), 5)
            out.append((text, trace["kind"], ("u", 1, "") in code_mode._pool))
        return out

    assert asyncio.run(go()) == [(NOT_STARTED, "worker", False)] * 2


def test_a_run_stopped_while_its_kernel_starts_frees_the_slot_and_a_run_waiting_on_it_ends(monkeypatch):
    class Stream:
        async def readline(self):
            await asyncio.Event().wait()

        async def read(self, n):
            return b""

    class Proc:
        # No pid: nothing here may ever signal a real process.
        returncode = None
        stdout = stderr = Stream()

        def kill(self):
            self.returncode = -9

    procs = []

    async def spawn(*args, **kwargs):
        procs.append(Proc())
        return procs[-1]

    monkeypatch.setattr(code_mode.asyncio, "create_subprocess_exec", spawn)

    async def go():
        first = asyncio.ensure_future(_start())
        await wait_until_async(lambda: procs)
        second = asyncio.ensure_future(_start())
        await asyncio.sleep(0)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        text, _ = await asyncio.wait_for(second, 5)
        return text, ("u", 1, "") in code_mode._pool

    assert asyncio.run(go()) == (NOT_STARTED, False)
    assert len(procs) == 1 and procs[0].returncode == -9


def test_serialization_errors_keep_call_results_until_a_successful_retry():
    runner = Runner()
    first, second, reused, after = runs("await read_file('a'); return () => 1;", "return () => 2;",
                                        "lastCalls[0].value", "typeof lastCalls", runner=runner)
    assert "not JSON-serializable" in first and "not JSON-serializable" in second
    assert (reused, after) == ("ok", "undefined") and len(runner.calls) == 1


def test_a_run_that_throws_after_its_reads_keeps_their_results_for_the_retry():
    runner = Runner(lambda name, args: (f"From host box:\nbody of {args['path']}", {"name": name, "status": "done", "host": "box"}))

    async def go():
        out = []
        for code in ("({a: await read_file('a.py'), b: await read_file('b.py'), c: typo})",
                     "lastCalls.map((c) => c.call + ' ' + c.subject + ' = ' + c.value).join('|')",
                     "typeof lastCalls"):
            out.append(await code_mode.run(json.dumps({"code": code, "description": "Read"}), call=runner,
                                           kernel=("u", 41, "")))
        return out

    (failed, f_trace), (reused, _), (after, _) = asyncio.run(go())
    assert f_trace["status"] == "error" and "typo is not defined" in failed and "kept in lastCalls" in failed
    assert reused.startswith("read_file a.py = body of a.py|read_file b.py = body of b.py")
    # The retry read nothing again; once a run succeeded, the kept results are gone.
    assert len(runner.calls) == 2 and after.startswith("undefined")
