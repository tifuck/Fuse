"""run_code: model-written JavaScript whose calls are real tool calls.

End to end: a real durable turn (provider faked at app.api.invoke_chat) on
the fake SSH host (in-memory files, scripted shell, nothing executed). The
code runs in the real worker process (a V8 isolate with no I/O); each call it
makes comes back to the turn's tool runner and reaches the fake host like a
direct call. Round cases run one tool round through tool_runner.run_tools
with the real tools on the fake host. Unit cases drive code_mode.run with a
recording fake runner.
"""
import asyncio
import collections
import json
import re
import time

import pytest

from app import agent_catalog, chat_history, chat_output, chat_prompts, chat_tools, chats, code_mode, hosts, workspace
from app.chat_generation import tool_jobs, tool_runner
from app.chat_generation.tool_jobs import ToolJob
from tests.core.helpers import fake_provider, run_async, run_turn, text_frames, tool_call_frames, wait_until_async
from tests.core.tools._support import make_project, new_thread

def project_thread(h):
    hosts.set_settings(h.uid, agent_coding=True)
    project = make_project(h.uid, h.host_id, h.root)
    return chats.create_thread(h.uid, model="offline", tools=[], kind="project", host_id=h.host_id, project_id=project)


def tool_results(body):
    return [m for m in body["messages"] if m.get("role") == "tool"]


def code_call(code, call_id="call-1"):
    return tool_call_frames([(call_id, "run_code", {"code": code, "description": "Check the services"})])


def test_the_code_reads_edits_and_runs_through_real_calls_and_only_its_result_reaches_the_model(ssh_host):
    fs = ssh_host.fs
    for name, timeout, retries in (("a", 30000, 3), ("b", 5000, 0), ("c", 45000, 3)):
        fs.write(f"{ssh_host.root}/services/{name}.json",
                 json.dumps({"timeout_ms": timeout, "retries": retries, "notes": "PADDING-MARKER " * 40}, indent=2))
    ssh_host.shell.on("make check", out="checks ok\n")
    code = """
const names = ["services/a.json", "services/b.json", "services/c.json"];
const rows = await Promise.all(names.map(async (p) => ({p, ...JSON.parse(await read_file(p))})));
const slow = rows.filter((r) => r.timeout_ms * (r.retries + 1) > 60000).map((r) => r.p);
for (const p of slow) await search_replace({path: p, old_string: '"retries": 3', new_string: '"retries": 1'});
const t = await run_terminal_command({command: "make check", description: "Run checks"});
return {slow, exit: t.exit_code, out: t.output.trim()};"""

    async def body():
        with fake_provider(code_call(code), text_frames("Lowered two retry counts.")) as provider:
            _, run = await run_turn(ssh_host.uid, "lower the slow retries", thread=project_thread(ssh_host))
        return run, provider.bodies

    run, bodies = run_async(body())

    assert run["status"] == "completed"
    # One call, one result: the code's return value, not the files it read.
    [result] = tool_results(bodies[1])
    assert result["tool_call_id"] == "call-1"
    returned = json.loads(value_of(result["content"]))
    assert returned == {"slow": ["services/a.json", "services/c.json"], "exit": 0, "out": "checks ok"}
    assert "PADDING-MARKER" not in json.dumps(bodies[1]["messages"])
    # Each call really ran on the host.
    assert '"retries": 1' in fs.text(f"{ssh_host.root}/services/a.json")
    assert '"retries": 1' in fs.text(f"{ssh_host.root}/services/c.json")
    assert '"retries": 0' in fs.text(f"{ssh_host.root}/services/b.json")
    assert ssh_host.shell.reached == ["make check"]
    # The user sees the code row and each call under it.
    head, *calls = run["message"]["tools"]
    assert (head["name"], head["status"]) == ("run_code", "done")
    assert sorted(t["name"] for t in calls) == ["read_file"] * 3 + ["run_terminal_command"] + ["search_replace"] * 2
    assert {t.get("parent") for t in calls} == {head["id"]}


def test_failed_calls_the_code_catches_do_not_count_toward_the_stall_stop(ssh_host):
    code = """
let missing = 0;
for (let i = 0; i < 25; i++) { try { await read_file(`nope${i}.txt`); } catch (e) { missing++; } }
return `missing ${missing}`;"""

    async def body():
        with fake_provider(code_call(code), text_frames("none of them exist")) as provider:
            _, run = await run_turn(ssh_host.uid, "check the files", thread=project_thread(ssh_host))
        return run, provider.bodies

    run, bodies = run_async(body())

    assert run["status"] == "completed" and run["message"]["content"] == "none of them exist"
    assert tool_results(bodies[1])[0]["content"].startswith("missing 25")
    assert bodies[1].get("tools"), "the stall stop would have dropped the tools"


class Runner:
    """Stand-in for the tool runner's call(name, args): records and answers."""

    def __init__(self, answer=None):
        self.calls = []
        self.answer = answer or (lambda name, args: ("From host box:\nok", {"name": name, "status": "done", "host": "box"}))

    async def __call__(self, name, args):
        self.calls.append((name, args))
        return self.answer(name, args)



def value_of(text: str) -> str:
    """A run_code result's value: what its <result> part holds, else the text before its closing [Fuse: …] lines."""
    m = re.search(r"<result>\n(.*?)\n</result>", text, re.S)
    return m.group(1) if m else text.split("\n[Fuse:")[0]

def run_code(code, runner, owner=(), **extra):
    return asyncio.run(code_mode.run(json.dumps({"code": code, "description": "Run the test", **extra}), call=runner, owner=owner))


def test_a_failed_call_throws_into_the_code_and_an_uncaught_one_lists_what_finished():
    def answer(name, args):
        if args.get("path") == "missing.txt":
            return "From host box:\nfile not found", {"name": name, "status": "error", "host": "box"}
        return "From host box:\nsaved", {"name": name, "status": "done", "host": "box"}

    text, trace = run_code("try { await read_file('missing.txt'); } catch (e) { return 'caught: ' + e.message; }", Runner(answer))
    assert trace["status"] == "done" and text.startswith("caught: read_file missing.txt: file not found")

    text, trace = run_code("await write_file({path: 'out.txt', content: 'x'});\nawait read_file('missing.txt');", Runner(answer))
    assert trace["status"] == "error" and trace["kind"] == "code_error"
    assert text.startswith("Error: read_file missing.txt: file not found") and "line 2" in text
    assert "- write_file out.txt: done" in text and "- read_file missing.txt: error" in text


def command_answer(exit_code, output, status="completed", job=""):
    """A Runner answer: run_terminal_command's text and trace for a command in
    this state; any other call is saved."""
    def answer(name, args):
        if name != "run_terminal_command":
            return "From host box:\nsaved", {"name": name, "status": "done", "host": "box"}
        head = [f"status: {status}"] + ([f"id: {job}"] if job else []) + ([f"exit_code: {exit_code}"] if status == "completed" else [])
        trace = {"name": name, "status": "running" if status == "running" else "done", "host": "box", "exit_code": exit_code}
        return "From host box:\n" + "\n".join(head) + f"\n\n{output}", trace
    return answer


def test_sh_returns_the_output_of_a_command_that_exits_0():
    text, trace = run_code("return await sh('make check');", Runner(command_answer(0, "checks ok\n")))

    assert trace["status"] == "done" and text.startswith("checks ok\n")


def test_a_failed_sh_stops_the_code_with_its_output_intact_and_the_users_line():
    # Output that reads like a stack line and an undefined name: neither may be rewritten or hinted at.
    output = "FAIL test_x\n    at Object.<anonymous> (<anonymous>:12:5)\nReferenceError: foo is not defined\n"
    runner = Runner(command_answer(1, output))

    text, trace = run_code("await write_file('a.txt', 'x');\nawait sh('npm   test');\nawait write_file('b.txt', 'y');", runner)

    assert trace["status"] == "error" and trace["kind"] == "command_failed"
    first, at, *_ = text.splitlines()
    assert first == "Error: sh npm test: exited 1" and "line 2" in at
    assert "--- output ---\n" + output in text
    assert "backtick" not in text and "run_code provides only" not in text
    assert "- run_terminal_command npm test: done, exit 1" in text and "- write_file a.txt: done\n" in text
    assert [args.get("path") or args.get("command") for _, args in runner.calls] == ["a.txt", "npm   test"]


def test_code_that_catches_a_failed_sh_goes_on_and_a_command_left_running_names_its_id():
    runner = Runner(command_answer(None, "recent output:\nbuilding", status="running", job="job_7"))

    text, trace = run_code("let why = '';\ntry { await sh('make build'); } catch (e) { why = e.message; }\n"
                           "await write_file('log.txt', why);\nreturn why;", runner)

    assert trace["status"] == "done"
    assert text.startswith("sh make build: moved to the background as job_7 and has not finished; do not run it again")
    assert [name for name, _ in runner.calls] == ["run_terminal_command", "write_file"]


def test_the_row_keeps_the_code_apart_from_what_the_model_got():
    text, trace = run_code("return 1 + 1;", Runner(), description="Add")

    assert trace["output"] == text and "return 1 + 1;" not in text
    assert chats._parse_tool_traces([trace], strict=True)[0]["code"] == "return 1 + 1;"


def test_code_without_a_description_does_not_run():
    runner = Runner()

    for extra in ({}, {"description": "  "}):
        text, trace = asyncio.run(code_mode.run(json.dumps({"code": "await read_file('a');", **extra}), call=runner))
        assert trace["kind"] == "invalid_arguments" and "needs a description" in text
    assert runner.calls == []


def test_only_the_offered_helpers_reach_the_runner_and_a_background_command_is_one():
    runner = Runner()

    text, _ = run_code("await run_code({code: '1'});", runner)
    assert "run_code is not defined" in text and "run_code provides only" in text
    assert runner.calls == []
    run_code("await monitor({command: 'tail -f log', description: 'Watch log'});", runner)
    assert runner.calls == [("monitor", {"command": "tail -f log", "description": "Watch log"})]
    runner = Runner()
    run_code("await run_terminal_command({command: 'make', background: true});", runner)
    assert runner.calls == [("run_terminal_command", {"command": "make", "background": True})]


def test_a_helper_the_code_shadowed_gets_its_own_fix_not_the_await_hint():
    text, _ = run_code("const { grep } = globalThis;\nreturn await grep('TODO');", Runner())

    assert "grep is not a function" in text and "grep is already defined in run_code" in text
    assert "Each helper is async" not in text
    text, _ = run_code("return read_file('a').foo();", Runner())
    assert "Each helper is async" in text


def test_write_file_takes_a_path_and_content_as_well_as_an_object():
    runner = Runner()

    text, trace = run_code("await write_file('out.txt', 'hi');\nawait write_file({path: 'b.txt', content: ''});\nreturn 'ok';", runner)

    assert trace["status"] == "done" and text.startswith("ok")
    assert runner.calls == [("write_file", {"path": "out.txt", "content": "hi"}), ("write_file", {"path": "b.txt", "content": ""})]


def test_a_script_that_never_yields_is_stopped_without_holding_the_event_loop():
    async def body():
        turns = 0
        stop = asyncio.Event()

        async def other_work():
            nonlocal turns
            while not stop.is_set():
                turns += 1
                await asyncio.sleep(0)

        other = asyncio.ensure_future(other_work())
        # The 1 s minimum timeout is the point of the test.
        text, trace = await code_mode.run(json.dumps({"code": "while (true) {}", "description": "Spin", "timeout": 1}), call=Runner())
        stop.set()
        await other
        return text, trace, turns

    text, trace, turns = asyncio.run(body())
    assert trace["kind"] == "timeout" and "timed out" in text
    assert turns > 100, "the server's event loop stalled while the script spun"


def test_an_explore_subagent_is_told_to_search_and_read_with_the_file_tools_not_the_shell():
    base = dict(instructions="", profile="", thread_context="", tools=[], coding=True, project_session=True,
                bound_label="box", loaded_tools=["read_file"], subagent=True)
    code = chat_prompts.build_system_prompt(**base, code_mode=True, subagent_type="explore")
    assert "use the file functions (list_dir, grep, glob, read_file) — not shell with ls/find/rg/grep/cat/sed" in code
    direct = chat_prompts.build_system_prompt(**base, code_mode=False, subagent_type="explore")
    assert "Use `list_dir`, `grep`, `glob`, and `read_file` — not shell" in direct
    # A plan agent has no shell to search with.
    assert "not shell with" not in chat_prompts.build_system_prompt(**base, code_mode=True, subagent_type="plan")


def test_the_coding_prompt_names_run_code_only_when_it_is_available():
    base = dict(instructions="", profile="", thread_context="", tools=[], coding=True, project_session=True,
                bound_label="box", loaded_tools=["read_file"])
    assert "run_code" in chat_prompts.build_system_prompt(**base, code_mode=True)
    assert "run_code" not in chat_prompts.build_system_prompt(**base, code_mode=False)


class _Connected:
    async def is_disconnected(self):
        return False


def one_round(h, code, **session):
    """One tool round holding a single run_code call, through the real runner
    and tools on the fake host: (the model's result, jobs, emitted events)."""
    call = {"id": "call-1", "type": "function", "function": {"name": "run_code", "arguments": json.dumps({"code": code, "description": "Run the test"})}}
    make_project(h.uid, h.host_id, h.root)
    _, thread_id = new_thread(h.uid)

    async def go():
        jobs, events = None, []
        async for item in tool_runner.run_tools(
                [call], user_id=h.uid, allowed_urls=set(), request=_Connected(), completion_i=0, budgets={},
                thread_id=thread_id,
                loaded=list(agent_catalog.WORKSPACE_NAMES), execute_tool=chat_tools.execute_tool,
                session={"coding": True, "bound_host_id": h.host_id, "bound_cwd": h.root, "run_id": "", **session}):
            if isinstance(item, list):
                jobs = item
            else:
                events.append(item)
        return jobs, events

    jobs, events = asyncio.run(go())
    return tool_jobs._tool_messages(jobs)[1]["content"], jobs, events


def test_reads_from_code_are_raw_windows_or_whole_files_up_to_the_cap(ssh_host, monkeypatch):
    monkeypatch.setattr(workspace, "_RAW_READ_MAX", 50_000)
    ssh_host.fs.write(f"{ssh_host.root}/big.txt", "".join(f"line {i}\n" for i in range(1, 3001)))
    ssh_host.fs.write(f"{ssh_host.root}/huge.txt", "x" * 79 + "\n" * 1 + ("y" * 79 + "\n") * 800)
    text, _, _ = one_round(ssh_host, """
const whole = await read_file("big.txt");
const part = await read_file({path: "big.txt", offset: 2, limit: 2});
let huge = "read";
try { await read_file("huge.txt"); } catch (e) { huge = e.message; }
return JSON.stringify({count: whole.trimEnd().split("\\n").length, last: whole.trimEnd().split("\\n").pop(), part, huge});""")

    got = json.loads(value_of(text))
    assert got["count"] == 3000 and got["last"] == "line 3000"
    assert got["part"] == "line 2\nline 3\n"
    assert "larger than 50000 characters" in got["huge"]


def test_calls_from_code_keep_the_agent_roles_limits(ssh_host):
    text, jobs, _ = one_round(ssh_host, 'try { await write_file({path: "x.txt", content: "x"}); return "wrote"; } '
                                        'catch (e) { return e.message; }', subagent_type="explore")

    assert text.startswith("write_file x.txt: explore subagents cannot write files")
    assert not ssh_host.fs.exists(f"{ssh_host.root}/x.txt")
    assert [j.name for j in jobs] == ["run_code", "write_file"] and jobs[1].parent == jobs[0].event_id


def test_an_unattended_run_code_cannot_read_outside_the_roots(ssh_host, monkeypatch):
    ssh_host.fs.write("/etc/hosts", "HOSTS-MARKER\n")
    reads = []
    real_read = workspace._read

    async def recording_read(*args, **kwargs):
        reads.append(args)
        return await real_read(*args, **kwargs)

    monkeypatch.setattr(workspace, "_read", recording_read)
    text, jobs, _ = one_round(ssh_host, 'try { return await read_file("/etc/hosts"); } catch (e) { return e.message; }',
                              unattended=True)

    assert "Unattended run" in text and "HOSTS-MARKER" not in text
    assert [j.name for j in jobs] == ["run_code", "read_file"] and reads == []


def test_a_long_run_shows_its_first_reads_and_keeps_no_copy_of_their_text(ssh_host):
    ssh_host.fs.write(f"{ssh_host.root}/a.txt", "alpha\n" * 10)
    text, jobs, events = one_round(ssh_host, """
let n = 0;
for (let i = 0; i < 45; i++) n += (await read_file("a.txt")).length;
await write_file({path: "total.txt", content: String(n)});
return n;""")

    assert text.startswith("2700") and ssh_host.fs.text(f"{ssh_host.root}/total.txt") == "2700"
    rows = {e["id"]: e["name"] for e in events if e.get("event") == "tool" and e.get("parent")}
    assert list(rows.values()).count("read_file") == tool_runner._CHILD_READ_ROWS and "write_file" in rows.values()
    assert len(jobs) == 1 + 45 + 1 and all(j.text == "" for j in jobs[1:])


def test_oversized_arguments_and_calls_past_the_cap_never_reach_the_runner():
    runner = Runner()
    text, _ = run_code('try { await write_file({path: "big", content: "x".repeat(400001)}); } catch (e) { return e.message; }', runner)
    assert "over 400000 characters" in text and runner.calls == []

    text, _ = run_code("let ok = 0;\nfor (let i = 0; i < 501; i++) { try { await read_file(`f${i}`); ok++; } "
                       "catch (e) { return `${ok} then ${e.message}`; } }", runner)
    assert text.startswith("500 then run_code allows at most 500 tool calls") and len(runner.calls) == 500


def test_the_worker_arg_limit_matches_a_direct_calls():
    from app.chat_generation.parsing import _ARG_LIMIT_FILE
    from app.code_worker import ARG_CHARS

    assert ARG_CHARS == _ARG_LIMIT_FILE


def test_a_failure_that_escapes_the_runner_stops_the_code_and_propagates():
    def answer(name, args):
        raise RuntimeError("checkpoint failed")

    runner = Runner(answer)
    with pytest.raises(RuntimeError, match="checkpoint failed"):
        run_code("await write_file({path: 'a', content: 'x'});\nawait write_file({path: 'b', content: 'y'});", runner)
    assert [args["path"] for _, args in runner.calls] == ["a"]


def test_a_result_that_cannot_be_masked_stops_the_code_instead_of_timing_out(monkeypatch):
    from app import secret_guard

    def broken(_user_id):
        raise RuntimeError("secret map unavailable")

    monkeypatch.setattr(secret_guard, "map_for", broken)
    runner = Runner()
    with pytest.raises(RuntimeError, match="secret map unavailable"):
        run_code("await write_file({path: 'a', content: 'x'});\nawait write_file({path: 'b', content: 'y'});",
                 runner, owner=(1, 1), timeout=30000)
    assert [args["path"] for _, args in runner.calls] == ["a"]


def test_a_run_waits_only_so_long_for_a_free_worker(monkeypatch):
    monkeypatch.setattr(code_mode, "KERNELS", 0)
    monkeypatch.setattr(code_mode, "SLOT_WAIT_S", 0.01)

    text, trace = run_code("return 1;", Runner())
    assert trace["kind"] == "busy" and "busy" in text


def test_a_zero_or_negative_timeout_means_the_default(monkeypatch):
    seen = []
    real = code_mode._go

    async def go(one, code, rec, timeout_s, *rest):
        seen.append(timeout_s)
        return await real(one, code, rec, timeout_s, *rest)

    monkeypatch.setattr(code_mode, "_go", go)
    for timeout in (0, -5):
        run_code("return 1;", Runner(), timeout=timeout)
    assert seen == [code_mode.DEFAULT_TIMEOUT_MS / 1000] * 2


def test_time_spent_on_a_permission_prompt_does_not_count_toward_the_deadline(monkeypatch):
    waited = [0.0]  # what the prompt added to the run's clock
    monkeypatch.setattr(code_mode, "_clock", lambda: time.monotonic() + waited[0])

    async def body():
        prompt_open = asyncio.Event()
        seen_open = []

        def paused():
            if prompt_open.is_set():
                seen_open.append(True)
            return prompt_open.is_set()

        async def call(name, args):
            prompt_open.set()
            # The user takes longer than the run's whole timeout (1 s, the minimum) to answer.
            waited[0] += 1.5
            await wait_until_async(lambda: seen_open)  # the deadline's clock passed over the prompt
            prompt_open.clear()
            return "From host box:\napproved", {"name": name, "status": "done", "host": "box"}

        return await code_mode.run(json.dumps({"code": "return await read_file('a');", "description": "Read a", "timeout": 1}),
                                   call=call, paused=paused)

    text, trace = asyncio.run(body())
    assert trace["status"] == "done" and text.startswith("approved")


def test_a_run_cut_off_mid_way_tells_the_model_which_changes_happened():
    head = ToolJob(0, "call-1", "run_code", json.dumps({"code": "..."}), "ts_0_0")
    wrote = ToolJob(0, "call-1", "write_file", json.dumps({"path": "a.txt"}), "ts_0_0_c1", parent="ts_0_0", done=True,
                    trace={"status": "done"})
    running = ToolJob(0, "call-1", "run_terminal_command", json.dumps({"command": "make deploy"}), "ts_0_0_c2", parent="ts_0_0")
    read = ToolJob(0, "call-1", "read_file", json.dumps({"path": "b.txt"}), "ts_0_0_c3", parent="ts_0_0", done=True,
                   trace={"status": "done"})

    assistant, result = tool_jobs._tool_messages([head, wrote, running, read])

    assert [c["function"]["name"] for c in assistant["tool_calls"]] == ["run_code"]
    assert result["content"].startswith("Tool interrupted")
    assert "- write_file a.txt: done" in result["content"] and "- run_terminal_command make deploy: outcome unknown" in result["content"]
    assert "b.txt" not in result["content"]


def test_a_run_cut_off_mid_way_shows_the_exit_code_of_each_finished_command():
    head = ToolJob(0, "call-1", "run_code", json.dumps({"code": "..."}), "ts_0_0")
    tested = ToolJob(0, "call-1", "run_terminal_command", json.dumps({"command": "npm test"}), "ts_0_0_c1", parent="ts_0_0",
                     done=True, trace={"status": "done", "exit_code": 1})
    running = ToolJob(0, "call-1", "run_terminal_command", json.dumps({"command": "make deploy"}), "ts_0_0_c2", parent="ts_0_0")

    _, result = tool_jobs._tool_messages([head, tested, running])

    assert result["content"].endswith("- run_terminal_command make deploy: outcome unknown\n- run_terminal_command npm test: done, exit 1")


def test_the_run_code_tip_follows_file_calls_and_shell_reads_made_one_per_step():
    def jobs(*names, status="done", command=""):
        return [ToolJob(0, f"c{i}", name, json.dumps({"command": command}), f"ts_{i}", trace={"status": status})
                for i, name in enumerate(names)]

    def code(calls):
        head = ToolJob(0, "c0", "run_code", "{}", "ts_0", trace={"status": "done"})
        return [head] + [ToolJob(0, "c0", "read_file", "{}", f"ts_0_c{n}", parent="ts_0", trace={"status": "done"})
                         for n in range(calls)]

    state = (collections.Counter(), 0)
    for step in (jobs("read_file"), jobs("grep"), jobs("run_terminal_command", command="cd src && sed -n '1,40p' a.js")):
        state = tool_jobs.code_tip_count(step, state)
    assert state == (collections.Counter({"read_file": 1, "grep": 1, "shell read": 1}), 0)
    # A command that is not a read, a failed run or a run of one call leave the row; a model that gives up on code
    # after a failed run still gets the tip.
    for step in (jobs("run_terminal_command", command="npm test"), jobs("run_code", status="error"), code(1)):
        assert tool_jobs.code_tip_count(step, state) == state
    # A step of several calls, or a run_code that made several, ends it: a write next to the command that runs it
    # already shares a round trip.
    for step in (jobs("read_file", "grep", "glob"), jobs("write_file", "run_terminal_command"), code(2)):
        assert tool_jobs.code_tip_count(step, state) == (collections.Counter(), 0)
    msgs = [{"role": "assistant"}, {"role": "tool", "content": "ok"}]
    tool_jobs.add_code_tip(msgs, state[0])
    assert "Your last 3 steps were one call each (" in msgs[1]["content"]
    assert "1 shell read" in msgs[1]["content"] and "rather than shell grep, sed or cat" in msgs[1]["content"]


def test_the_run_code_tip_comes_back_after_each_streak_up_to_the_turns_limit():
    def lone(i):
        return [ToolJob(0, f"c{i}", "run_terminal_command", json.dumps({"command": f"grep -n x f{i}"}), f"ts_{i}",
                        trace={"status": "done"})]

    state, tips = (collections.Counter(), 0), 0
    for i in range(3 * (tool_jobs.CODE_TIPS + 2)):
        msgs = [{"role": "assistant"}, {"role": "tool", "content": "ok"}]
        _, _, state = tool_jobs.add_step_tip(msgs, lone(i), None, None, state)
        tips += "[Fuse] Your last 3 steps" in msgs[1]["content"]
    assert tips == tool_jobs.CODE_TIPS


def test_the_wrap_tip_follows_run_code_calls_in_a_row_that_only_passed_one_call_through():
    def run(i, calls, status="done", code="const r = await run_terminal_command('ls');\nreturn r.output;"):
        head = ToolJob(0, f"c{i}", "run_code", "{}", f"ts_{i}", trace={"status": status, "code": code})
        return [head] + [ToolJob(0, f"c{i}", "run_terminal_command", "{}", f"ts_{i}_c{n}", parent=f"ts_{i}",
                                 trace={"status": "done"}) for n in range(calls)]

    # The first one gets the tip: one is enough for a model to copy it.
    state, tip = tool_jobs.wrap_tip(run(0, 1))
    assert state == (1, 1)
    assert "Your last run_code call wrapped one run_terminal_command call" in tip
    assert "Make your next call directly: run_terminal_command({...}), not run_code" in tip
    # Failed runs and runs that made no call leave the row alone.
    assert tool_jobs.wrap_tip(run(1, 1, status="error") + run(2, 0), state) == (state, "")
    state, tip = tool_jobs.wrap_tip(run(3, 1), state)
    assert state == (2, 2) and "Your last 2 run_code calls each wrapped one" in tip
    # Each further one gets the tip again, up to the turn's limit.
    for i in range(4, 2 + tool_jobs.WRAP_TIPS):
        state, tip = tool_jobs.wrap_tip(run(i, 1), state)
        assert tip
    state, tip = tool_jobs.wrap_tip(run(99, 1), state)
    assert state == (tool_jobs.WRAP_TIPS + 1, tool_jobs.WRAP_TIPS) and not tip
    # A run of several calls, or one that works on its single result, ends the row.
    assert tool_jobs.wrap_tip(run(9, 2), (2, 0))[0] == (0, 0)
    assert tool_jobs.wrap_tip(run(10, 1, code="a\nb\nc\nd"), (2, 0))[0] == (0, 0)


def test_a_wrapped_sh_gets_the_wrap_tip_without_the_exit_code_claim_and_a_failed_one_leaves_the_row():
    def run(status="done", kind=""):
        head = ToolJob(0, "c0", "run_code", "{}", "ts_0", trace={"status": status, "kind": kind, "code": "return await sh('make check');"})
        return [head, ToolJob(0, "c0", "run_terminal_command", "{}", "ts_0_c0", parent="ts_0", trace={"status": "done", "exit_code": 0})]

    state, tip = tool_jobs.wrap_tip(run())
    assert state == (1, 1) and "wrapped one run_terminal_command call" in tip and "exit code" not in tip
    assert tool_jobs.wrap_tip(run("error", "command_failed"), state) == (state, "")


def test_a_call_the_step_gate_held_back_counts_for_no_tip():
    failed = ToolJob(0, "c0", "write_file", "{}", "ts_0", trace={"status": "error"})
    held = ToolJob(1, "c1", "search_replace", "{}", "ts_1", trace={"status": "error", "kind": "not_run"})
    assert tool_jobs.code_tip_count([failed, held], (collections.Counter(), 0)) == (collections.Counter(), 0)
    assert tool_jobs.ack_tip([failed, held], (collections.Counter(search_replace=1), 0)) == ((collections.Counter(search_replace=1), 0), "")
    # A run whose one call was held back wrapped nothing.
    head = ToolJob(2, "c2", "run_code", "{}", "ts_2", trace={"status": "done", "code": "return await sh('ls');"})
    child = ToolJob(2, "c2", "run_terminal_command", "{}", "ts_2_c0", parent="ts_2", trace={"status": "error", "kind": "not_run"})
    assert tool_jobs.wrap_tip([head, child], (1, 1)) == ((1, 1), "")


def ack_step(i, name, status="done", **trace):
    return [ToolJob(0, f"c{i}", name, "{}", f"ts_{i}", trace={"status": status, **trace})]


def test_the_ack_tip_comes_from_the_second_lone_step_whose_result_the_next_call_did_not_need():
    state, tip = tool_jobs.ack_tip(ack_step(0, "todo_write"))
    assert not tip
    # Not counted: a failed edit, a command that printed a lot or exited 1, a run_code, two calls in one step.
    for step in (ack_step(1, "search_replace", "error"),
                 ack_step(2, "run_terminal_command", exit_code=0, output_chars=500),
                 ack_step(3, "run_terminal_command", exit_code=1, output_chars=10),
                 ack_step(4, "run_code"), ack_step(5, "write_file") + ack_step(6, "read_file")):
        assert tool_jobs.ack_tip(step, state) == (state, "")
    state, tip = tool_jobs.ack_tip(ack_step(7, "run_terminal_command", exit_code=0, output_chars=12), state)
    assert tip.startswith("[Fuse] 2 of your steps this turn were one call whose result you did not need")
    assert "(1 todo_write, 1 run_terminal_command)" in tip and "Send such a call in the same step as the call that follows it" in tip
    for i in range(8, 7 + tool_jobs.ACK_TIPS):
        state, tip = tool_jobs.ack_tip(ack_step(i, "search_replace"), state)
        assert tip
    state, tip = tool_jobs.ack_tip(ack_step(99, "search_replace"), state)
    assert state[1] == tool_jobs.ACK_TIPS and not tip


def test_a_step_gets_one_tip_and_a_run_code_tip_that_loses_waits_for_a_later_step():
    def results():
        return [{"role": "assistant"}, {"role": "tool", "content": "ok"}]

    states = ((0, 0), (collections.Counter(), 0), (collections.Counter(), 0))
    shown = []
    for i, name in enumerate(("search_replace", "search_replace", "write_file", "read_file")):
        msgs = results()
        states = tool_jobs.add_step_tip(msgs, ack_step(i, name), *states)
        shown.append(msgs[1]["content"])
    # Steps 2 and 3 get the ack tip (the run_code tip is due at step 3 and waits); step 4 gets the run_code tip.
    assert shown[0] == "ok" and all(text.count("[Fuse]") == 1 for text in shown[1:])
    assert "were one call" in shown[1] and "were one call" in shown[2]
    assert "Your last 4 steps were one call each" in shown[3] and states[2] == (collections.Counter(), 1)


def test_recovered_history_replays_run_code_but_not_the_calls_it_made():
    message = {"id": "m1", "tools": [{"id": "ts_0_0", "name": "run_code", "status": "done", "output": "42"},
                                      {"id": "ts_0_0_c1", "name": "read_file", "status": "done", "path": "a", "parent": "ts_0_0"}]}

    rows = chat_history._trace_rows(message)
    assert [r["tool_calls"][0]["function"]["name"] for r in rows if r["role"] == "assistant"] == ["run_code"]


def test_a_call_run_code_made_is_placed_under_it_even_when_another_call_ran_meanwhile():
    out = chat_output.Output({"message": {}})
    for event in ({"id": "ts_0_0", "name": "run_code"}, {"id": "ts_0_0_c1", "name": "read_file", "parent": "ts_0_0"},
                  {"id": "ts_0_1", "name": "web_search"}, {"id": "ts_0_0_c2", "name": "grep", "parent": "ts_0_0"}):
        out.apply({"fuse": {"event": "tool", "status": "running", **event}})

    assert [part["id"] for part in out.message["segments"] if part["type"] == "tool"] == ["ts_0_0", "ts_0_0_c1", "ts_0_0_c2", "ts_0_1"]


def test_a_one_host_list_in_code_is_that_host_and_an_empty_one_is_not():
    runner = Runner()
    run_code("await run_terminal_command({command: 'uptime', host: ['web']});\n"
             "await run_terminal_command({command: 'uptime', host: ['']});", runner)
    assert [args["host"] for _, args in runner.calls] == ["web", [""]]


def test_a_shell_variable_left_in_a_template_string_gets_the_template_hint_not_the_helpers_hint():
    text, _ = run_code("return await run_terminal_command(`grep -n x ${sel}`);", Runner())
    assert "sel is not defined" in text and "or \\${sel}" in text and "run_code provides only" not in text

    text, _ = run_code("return await run_code({code: 'x'});", Runner())
    assert "run_code provides only" in text and "backtick" not in text
    text, _ = run_code("return await fetch('https://invalid.test');", Runner())
    assert "run_code provides only" in text and "backtick" not in text


def test_a_cut_run_code_result_says_the_calls_already_ran(small_code_result):
    head = ToolJob(0, "call-1", "run_code", "{}", "ts_0_0", text="x" * 30_000, done=True, trace={"status": "done"})

    _, result = tool_jobs._tool_messages([head])

    assert len(result["content"]) <= tool_jobs.TOOL_RESULT_CHARS
    assert "of 30000 characters" in result["content"] and "do not run its edits or commands again" in result["content"]


def test_a_cut_value_is_kept_whole_for_its_chat_and_a_later_run_reads_the_rest(ssh_host):
    text, jobs, _ = one_round(ssh_host, 'return Array.from({length: 20000}, (_, i) => `row ${i}`).join("\\n");')
    whole = "\n".join(f"row {i}" for i in range(20000))
    assert len(whole) > code_mode.VALUE_CHARS
    ident = re.search(r'read_result\("(r_[0-9a-f]+)"\)', text).group(1)
    # Cut head and tail where marked, within the limit, the rest named by its id.
    assert f"of {len(whole)} cut:" in text and len(text) <= tool_jobs.CODE_RESULT_CHARS
    assert text.startswith(whole[:1000]) and whole[-1000:] in text

    owner = code_mode._kept[ident][1]
    assert owner[0] == ssh_host.uid
    rest, _ = run_code(f'return await read_result("{ident}", {{offset: 100000, limit: 9}});', Runner(), owner=owner)
    assert rest.startswith(whole[100000:100009])

    other, _ = run_code(f'try {{ return await read_result("{ident}"); }} catch (e) {{ return e.message; }}',
                        Runner(), owner=(ssh_host.uid, -1))
    assert other.startswith(f"no kept result {ident}")


def test_kept_results_expire_and_the_oldest_go_first_past_the_cap(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(code_mode, "_clock", lambda: now[0])
    monkeypatch.setattr(code_mode, "_kept", collections.OrderedDict())
    monkeypatch.setattr(code_mode, "_kept_chars", 0)
    monkeypatch.setattr(code_mode, "KEEP_CHARS", 10)
    first = code_mode.keep((1, 1), "aaaaaa")
    second = code_mode.keep((1, 1), "bbbbbb")
    assert first not in code_mode._kept and second in code_mode._kept

    now[0] += code_mode.KEEP_S
    assert code_mode._read_kept((1, 1), json.dumps({"id": second}))["ok"] is False
    assert code_mode._kept_chars == 0


def test_a_cut_result_keeps_its_calls_line(small_code_result):
    text = "x" * 30_000 + "\n[Fuse: 3 calls: read_file×3]"
    head = ToolJob(0, "call-1", "run_code", "{}", "ts_0_0", text=text, done=True, trace={"status": "done"})

    _, result = tool_jobs._tool_messages([head])

    assert len(result["content"]) <= tool_jobs.TOOL_RESULT_CHARS
    assert result["content"].endswith("\n[Fuse: 3 calls: read_file×3]") and "result cut at" in result["content"]


def test_a_run_that_only_reads_a_kept_result_counts_that_read(monkeypatch):
    monkeypatch.setattr(code_mode, "_kept", collections.OrderedDict())
    monkeypatch.setattr(code_mode, "_kept_chars", 0)
    ident = code_mode.keep((1, 1), "abcdef")

    text, _ = run_code(f'return await read_result("{ident}", {{offset: 2, limit: 2}});', Runner(), owner=(1, 1))

    assert text == "cd\n[Fuse: 1 call: read_result×1]"



def test_a_helper_call_with_wrong_argument_names_is_refused_with_the_names_it_takes():
    runner = Runner()
    text, _ = run_code("return await read_file({file: 'a.py'});", runner)
    assert "read_file has no argument file; it takes path" in text and runner.calls == []

    text, _ = run_code("return await write_file({path: 'a.txt'});", runner)
    assert "write_file needs content" in text and runner.calls == []


def test_a_type_mistake_gets_the_type_hint_and_a_comma_path_gets_the_path_hint():
    text, _ = run_code("return (await glob('*.py')).sort();", Runner())
    assert ".split(" in text and "Each helper is async" not in text

    def missing(name, args):
        return "From host box:\nNo such file or directory", {"name": name, "status": "error", "host": "box"}

    text, _ = run_code("return await grep({pattern: 'x', path: 'a.py,b.py'});", Runner(missing))
    assert "grep a.py,b.py: No such file or directory (path is one file or directory" in text



def test_an_edit_from_code_that_misses_says_why_it_may_have_missed():
    def miss(name, args):
        return ("From host box:\nedit 3 of 4: old_string not found; no edits were applied\nClosest text: x = 1",
                {"name": name, "status": "error", "host": "box"})

    code = "await search_replace({path: 'a.py', edits: [{old_string: 'a', new_string: 'b'}, {old_string: 'c', new_string: 'd'}, " \
           "{old_string: String.raw`s = \"\\n\"`, new_string: 'e'}, {old_string: 'f', new_string: 'g'}]});"
    text, _ = run_code(code, Runner(miss))

    assert "old_string has backslashes" in text and "edits apply in order" in text and "Closest text: x = 1" in text
