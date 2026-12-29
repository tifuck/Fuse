"""Real run_code worker, recording tools only. No commands or interactive effects run."""
import asyncio
import json
import re

from app import agent_catalog, chat_tools, code_mode, code_worker
from tests.core.tools.test_code_mode import Runner, run_code, value_of
from tests.core.tools.test_code_mode_repl import Moves


CALLS = {
    "search_tools": {"query": "skills"},
    "load_skill": {"names": ["ponytail", "debug"], "host": "box"},
    "propose_skill": {"name": "audit", "description": "Review", "body": "Review changes"},
    "propose_task": {"name": "Check", "prompt": "Report", "trigger": {"kind": "daily", "at": "09:00"}},
    "todo_write": {"todos": [{"content": "Read", "status": "completed"}]},
    "monitor": {"description": "Watch progress", "command": "status", "pattern": "ready"},
    "get_command_output": {"id": "job", "timeout_ms": 0},
    "kill_command": {"id": "job"},
    "list_subagents": {},
    "kill_subagent": {"id": "agent", "reason": "Finished"},
    "search_models": {"query": "glm"},
    "remember": {"name": "timezone-cet", "type": "user", "scope": "global", "description": "Local time", "body": "Berlin, CET"},
    "recall": {"names": ["format"]},
    "forget": {"name": "format"},
    "create_artifact": {"title": "Guide", "path": "guide.md", "host": "box"},
    "read_artifact": {"identifier": "guide", "offset": 1},
    "edit_artifact": {"identifier": "guide", "edits": [{"old_string": "old", "new_string": "new"}]},
    "update_artifact": {"identifier": "guide", "base_version": 2, "markdown": "Done"},
}


def test_registry_covers_all_tools_except_the_repl_itself_and_local_result_paging():
    expected = (set(agent_catalog.SCHEMAS) | {agent_catalog.READ_TRANSCRIPT_SCHEMA["function"]["name"]}
                | set(chat_tools.SCHEMAS) | set(chat_tools.MEMORY_TOOL_IDS))
    assert set(code_worker.HELPERS) == expected - {"run_code", "read_result"}
    assert set(code_mode._EXAMPLE_ARGS) == set(code_worker.HELPERS)
    assert code_mode.CODE_ONLY_DIRECT == {"run_code", "write_file", "search_replace"}
    assert code_mode.CODE_ONLY_HIDDEN == (expected | {"read_result"}) - code_mode.CODE_ONLY_DIRECT
    assert len(code_mode.CODE_ONLY_HIDDEN) == 33
    assert set(code_worker.MUTATING) <= code_worker.CHECKPOINTED
    assert (set(CALLS) - {"recall", "list_subagents", "search_models", "search_tools", "read_artifact"}
            | {"spawn_subagent", "get_subagent_output"}) <= code_worker.CHECKPOINTED


def test_per_turn_signatures_in_both_modes_match_permissions_and_do_not_leak_between_roles():
    def offered(only, role, names):
        schema = code_mode.schema_for(only, role, helpers=tuple(names))
        text = schema["function"]["description"]
        names = set(re.findall(r"declare function (\w+)\(", text))
        if not only:
            short = re.search(r"Other async helpers \(same arguments as the tools\): ([\w, ]+)\.", text)
            assert short and "declare function load_skill(" not in text
            names.update(short[1].split(", "))
        return names & set(code_worker.HELPERS), text

    for only in (True, False):
        allowed, text = offered(only, "main", (*code_worker.HELPERS, "read_result"))
        assert allowed == set(code_worker.HELPERS) - {"read_transcript"}
        assert "read_transcript" not in text
        assert "declare function read_result(" in text
        if only:
            assert "await load_skill({names:['ponytail','debug']})" in text
        for kind, role in (("explore", agent_catalog.EXPLORE_TOOLS), ("plan", agent_catalog.PLAN_TOOLS)):
            allowed, text = offered(only, kind, code_worker.HELPERS)
            assert allowed == set(role) | {"search_tools", "load_skill", "todo_write"}
            assert "declare function edit(" not in text and "spawn_subagent" not in text
        allowed, text = offered(only, "main", ("recall", "search_tools", "read_result"))
        assert allowed == {"recall", "search_tools"}
        assert not any(name in text for name in ("remember", "forget", "web_search", "load_skill", "read_chat"))


def test_every_new_helper_forwards_one_call_and_preserves_its_result_type():
    structured = {"search_tools": {"skills": []}, "list_subagents": [{"id": "agent"}],
                  "search_models": {"models": ["glm"]}, "recall": {"memories": []}}
    commands = {"monitor": {"id": "job", "status": "running", "exit_code": None, "output": "ready"},
                "get_command_output": {"id": "job", "status": "completed", "exit_code": 0, "output": "OK"}}

    def answer(name, args):
        if name == "monitor":
            return "status: running\nid: job\n\nrecent output:\nready\nAdvice", {"status": "running", "output": "ready"}
        if name == "get_command_output":
            return "status: completed\nid: job\nexit_code: 0\n\nOK", {"status": "done", "exit_code": 0}
        text = json.dumps(structured[name]) if name in structured else name
        return text, {"status": "done"}

    runner = Runner(answer)
    code = ",\n".join(f"await {name}({json.dumps(args)})" for name, args in CALLS.items())
    text, trace = run_code(f"return [{code}];", runner)
    assert trace["status"] == "done" and trace["calls"] == 18, text
    assert runner.calls == list(CALLS.items())
    assert json.loads(value_of(text)) == [{**structured, **commands}.get(name, name) for name in CALLS]


def test_non_json_results_and_skill_file_text_survive_and_failed_calls_throw():
    def answer(name, args):
        if name == "load_skill":
            return "Reference text", {"status": "done"}
        if name == "search_tools":
            return '{"error":"not loaded"}', {"status": "error"}
        return "plain text", {"status": "done"}

    runner = Runner(answer)
    text, _ = run_code("""
const results = [await recall(), await list_subagents(), await search_models(),
                 await load_skill({name: 'debug', file: 'docs.md'}), await load_skill('debug')];
try { await search_tools({names: ['unknown']}); } catch (e) { results.push(e.message); }
return results;""", runner)
    results = json.loads(value_of(text))
    assert results[:-1] == ["plain text"] * 3 + ["Reference text"] * 2
    assert "search_tools" in results[-1] and "not loaded" in results[-1]
    assert runner.calls[3:5] == [("load_skill", {"name": "debug", "file": "docs.md"}), ("load_skill", {"name": "debug"})]


def test_bad_argument_names_empty_schema_and_invalid_batches_never_reach_runner():
    runner = Runner()
    bad = [f"{name}({{bogus: true}})" for name in CALLS]
    bad += ["remember({name:'test'})", "forget()", "forget({name:42})", "recall({names:[null]})",
            "monitor({description:'Watch'})", "load_skill()", "load_skill({names:[]})", "load_skill({name:'a',file:42})",
            "load_skill({names:['a'],file:'doc'})", "load_skill({names:['a'],name:'b'})",
            "load_skill({names:'a'})", "load_skill({names:[null]})", "load_skill({names:Array(9).fill('a')})"]
    code = ",\n".join(f"await {call}.catch(e => e.message)" for call in bad)
    text, trace = run_code(f"return [{code}]", runner)
    assert trace["status"] == "done" and not runner.calls, text
    messages = json.loads(value_of(text))
    assert len(messages) == len(bad)
    for call, message in zip(bad, messages):
        assert message.startswith(call.split("(")[0]) and "e.g." in message, message


def test_terminal_job_results_resolve_but_unknown_jobs_reject():
    from app.command_render import render

    def answer(name, args):
        state = args["id"]
        if state == "missing":
            return "not found", {"status": "error", "kind": "not_found"}
        return render({"status": state, "id": state, "out": "partial", "background": True,
                       "error": "job stopped", "kind": "monitor", "event_count": 3}, tool=name)

    text, trace = run_code("""
const result = [];
for (const id of ['timed_out','cancelled','lost','interrupted']) {
    const job = await get_command_output({id});
    result.push([job.status, job.id, job.output, job.error, job.event_count]);
}
result.push(await get_command_output('missing').catch(e => e.message));
return result;""", Runner(answer))
    assert trace["status"] == "done", text
    result = json.loads(value_of(text))
    assert result[:-1] == [[s, s, "partial", "job stopped", 3] for s in ("timed_out", "cancelled", "lost", "interrupted")]
    assert "not found" in result[-1]


def test_monitor_inspection_returns_job_state_not_the_settled_tool_or_advice():
    def answer(name, args):
        return ("status: running\nid: job\n\n[stderr]\nwarn\nMatching stdout lines are injected as events.",
                {"status": "done", "execution_status": "running", "elapsed_ms": 3, "event_count": 1, "output": ""})

    text, _ = run_code("await get_command_output('job', {timeout_ms:0})", Runner(answer))
    assert json.loads(value_of(text)) == {"id": "job", "status": "running", "exit_code": None, "output": "",
                                         "event_count": 1, "elapsed_ms": 3, "stderr": "warn"}


def test_detached_snippet_cannot_invoke_interactive_or_control_helpers():
    moves, runner = Moves(), Runner()
    calls = ",\n".join(f"{name}({json.dumps(args)}).catch(e => e.message)" for name, args in CALLS.items())

    async def go():
        request = {"description": "Background calls", "background": True, "code": f"return Promise.all([{calls}])"}
        text, _ = await code_mode.run(json.dumps(request), call=runner, kernel=("u", 1, ""),
                                      background=moves.background, only=True)
        return (await moves.jobs["j1"])[0] if moves.jobs else text

    text = asyncio.run(go())
    assert not moves.calls and not runner.calls
    assert text.count("not available once run_code moved to the background") == len(CALLS)
    assert "call it directly" not in text


def test_host_failure_stops_monitor_but_not_cleanup_or_independent_effects():
    seen = []
    ready = asyncio.Event()

    async def call(name, args):
        seen.append(name)
        if name == "write_file":
            await asyncio.wait_for(ready.wait(), 2)
            return "failed", {"status": "error"}
        if name == "todo_write":
            ready.set()
        return "ok", {"status": "done"}

    text, _ = run_code("""
const r = await Promise.allSettled([write_file('a', 'body'), monitor({description:'Watch',command:'status'}),
                                    kill_command({id:'job'}), todo_write({todos:[]})]);
return r.map(x=> x.reason?.message || x.value);""", call)
    assert seen == ["write_file", "kill_command", "todo_write"]
    assert "Not run: write_file" in text


def test_cleanup_unblocks_a_command_and_does_not_gate_unrelated_host_edits():
    released = asyncio.Event()
    seen = []

    async def call(name, args):
        seen.append(name)
        if name == "run_terminal_command":
            await asyncio.wait_for(released.wait(), 2)
        if name == "kill_command":
            released.set()
            return "not found", {"status": "error"}
        return "ok", {"status": "done"}

    text, trace = run_code("""
await Promise.allSettled([run_terminal_command({command:'wait',host:'one'}),
                          kill_command({id:'other'}), write_file({host:'two', path:'a', content:'x'})]);""", call)
    assert trace["status"] == "done", text
    assert sorted(seen) == ["kill_command", "run_terminal_command", "write_file"]


def test_independent_agents_can_start_and_be_stopped_while_another_spawn_waits():
    started = set()
    ready = asyncio.Event()

    async def call(name, args):
        started.add(args.get("prompt") or name)
        if len(started) == 3:
            ready.set()
        await asyncio.wait_for(ready.wait(), 2)
        return "ok", {"status": "done"}

    text, trace = run_code("""
await Promise.all([spawn_subagent({description:'Review UI', prompt:'UI'}),
                   spawn_subagent({description:'Review API', prompt:'API'}),
                   kill_subagent({id:'earlier'})]);""", call)
    assert trace["status"] == "done" and started == {"UI", "API", "kill_subagent"}, text


def test_chat_effects_keep_order_within_each_resource_only():
    groups = [("remember", "recall", "forget"), ("create_artifact", "edit_artifact", "read_artifact"),
              ("todo_write", "todo_write"), ("kill_subagent", "list_subagents")]
    entered, finished = [], []
    ready = asyncio.Event()

    async def call(name, args):
        entered.append(name)
        if len(entered) == len(groups):
            assert set(entered) == {group[0] for group in groups}
            ready.set()
        await asyncio.wait_for(ready.wait(), 2)
        finished.append(name)
        return "ok", {"status": "done"}

    calls = ",\n".join(f"{name}({json.dumps(CALLS[name])})" for group in groups for name in group)
    text, trace = run_code(f"await Promise.all([{calls}]); 'done'", call)
    assert trace["status"] == "done", text
    for group in groups:
        assert tuple(name for name in finished if name in group) == group


def test_long_waits_and_copies_pause_the_deadline_and_stay_in_foreground():
    for wait_call in (
        "await get_subagent_output({id:'child'})",
        "await copy_file({path:'dist.tgz', to_host:['web1']})",
    ):
        moves = Moves()
        seen = []

        async def call(name, args):
            seen.append(name)
            if name in ("get_subagent_output", "copy_file"):
                await asyncio.sleep(0.3)
            return f"ok:{name}", {"status": "done"}

        async def go():
            code = f"const first = {wait_call}; const second = await create_artifact({{title:'Out', markdown: first}}); return [first, second];"
            return await code_mode.run(
                json.dumps({"description": "Wait then publish", "code": code}),
                call=call, kernel=("u", 1, ""), background=moves.background, detach_s=0.12, only=True,
            )

        text, trace = asyncio.run(go())
        assert trace["status"] == "done" and not trace.get("background"), text
        assert not moves.jobs and not moves.calls
        assert seen[1] == "create_artifact" and "ok:create_artifact" in text


def test_monitor_stdout_containing_stderr_marker_is_not_misclassified():
    from app.command_render import render

    def answer(name, args):
        err = "real warn" if args["id"] == "with_err" else ""
        return render({"status": "completed", "id": args["id"], "out": "ready\n\n[stderr]\nstdout tail",
                       "err": err, "exit_code": 0, "background": True, "kind": "monitor", "event_count": 1}, tool=name)

    text, trace = run_code(
        "return [await get_command_output('no_err'), await get_command_output('with_err')];",
        Runner(answer),
    )
    assert trace["status"] == "done", text
    no_err, with_err = json.loads(value_of(text))
    assert no_err["output"] == "ready\n\n[stderr]\nstdout tail" and "stderr" not in no_err
    assert with_err["output"] == "ready\n\n[stderr]\nstdout tail" and with_err["stderr"] == "real warn"

