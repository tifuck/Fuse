"""run_code changes after Claude Code's Code Mode: code-only agents, the
step-cost framing, notes beside a value, per-run counts, the console part,
and the early move to the background in unattended chats."""
from __future__ import annotations

import asyncio
import json

from app import agent_catalog, chat_prompts, chat_tools, code_mode
from app.chat_generation import tool_jobs, tool_runner
from tests.core.helpers import fake_provider, run_async, run_turn, text_frames, tool_call_frames
from tests.core.tools._support import make_project, new_thread
from tests.core.tools.test_code_mode import Runner, _Connected, one_round, project_thread, run_code
from tests.core.tools.test_code_mode_repl import Moves

BASE = dict(instructions="", profile="", thread_context="", tools=[], coding=True, project_session=True,
            bound_label="box", loaded_tools=list(agent_catalog.WORKSPACE_NAMES))


def test_code_only_is_every_model_and_agent_by_default_and_follows_the_settings(monkeypatch):
    from app.config import Settings

    defaults = Settings.model_fields
    monkeypatch.setattr(code_mode, "available", lambda: True)
    monkeypatch.setattr(code_mode.settings, "code_only_models", defaults["code_only_models"].default)
    for kind in ("main", "general-purpose", "explore", "plan"):
        assert code_mode.code_only("zai/glm-5.3", kind) and code_mode.code_only("claude/claude-opus-5-5", kind)
    monkeypatch.setattr(code_mode.settings, "code_only_models", "claude-")
    assert not code_mode.code_only("zai/glm-5.3", "main")
    monkeypatch.setattr(code_mode.settings, "code_only_agents", "explore")
    assert not code_mode.code_only("claude/claude-opus-5-5", "main")
    monkeypatch.setattr(code_mode.settings, "code_only_models", "")
    assert not code_mode.code_only("claude/claude-opus-5-5", "general-purpose")
    monkeypatch.setattr(code_mode.settings, "code_only_models", "(")
    assert not code_mode.code_only("claude/claude-opus-5-5", "general-purpose")


def test_a_code_only_prompt_has_no_direct_file_tools_to_choose():
    only = chat_prompts.build_system_prompt(**BASE, code_mode=True, code_only=True)
    assert "`run_code` is your only file and shell tool" in only and "Choosing, for each step" not in only
    loaded = next(line for line in only.splitlines() if line.startswith("Loaded tools:"))
    assert "read_file" not in loaded and "In code, use the file functions" in only
    hybrid = chat_prompts.build_system_prompt(**BASE, code_mode=True)
    assert "Choosing, for each step" in hybrid and "each step is a full model round trip" in hybrid
    explore = chat_prompts.build_system_prompt(**{**BASE, "loaded_tools": ["read_file"]}, code_mode=True, code_only=True,
                                               subagent=True, subagent_type="explore")
    assert "Every read, search and command in this session" in explore


def test_a_turn_for_a_code_only_model_offers_run_code_and_no_direct_file_tools(ssh_host, monkeypatch):
    monkeypatch.setattr(code_mode.settings, "code_only_models", "^offline$")
    monkeypatch.setattr(code_mode.settings, "code_only_agents", "main")

    async def body():
        with fake_provider(text_frames("ok")) as provider:
            await run_turn(ssh_host.uid, "look around", thread=project_thread(ssh_host))
        return provider.bodies[0]

    sent = run_async(body())
    names = {t["function"]["name"] for t in sent["tools"]}
    assert "run_code" in names and not names & set(code_mode.CODE_ONLY_HIDDEN)
    run_code = next(t for t in sent["tools"] if t["function"]["name"] == "run_code")
    assert "declare function $(" in run_code["function"]["description"]
    assert "`run_code` is your only file and shell tool" in sent["messages"][0]["content"]


def test_a_code_only_agents_direct_file_call_is_refused_with_the_run_code_form(ssh_host):
    make_project(ssh_host.uid, ssh_host.host_id, ssh_host.root)
    _, thread_id = new_thread(ssh_host.uid)
    call = {"id": "call-1", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "a"})}}

    async def go():
        async for item in tool_runner.run_tools(
                [call], user_id=ssh_host.uid, allowed_urls=set(), request=_Connected(), completion_i=0, budgets={},
                thread_id=thread_id, loaded=list(agent_catalog.WORKSPACE_NAMES), execute_tool=chat_tools.execute_tool,
                session={"coding": True, "bound_host_id": ssh_host.host_id, "bound_cwd": ssh_host.root, "run_id": "",
                         "code_only": True}):
            if isinstance(item, list):
                return item

    [job] = asyncio.run(go())
    assert job.trace["status"] == "error" and "call it inside run_code" in tool_jobs._tool_messages([job])[1]["content"]


def test_a_value_says_which_helper_names_stayed_local_and_when_a_promise_became_text():
    text, _ = run_code("const file = 'a.py';\nfile", Runner())
    assert "this run's own `file` stayed in this run" in text
    text, _ = run_code("const p = read_file('a');\n'got ' + p", Runner())
    assert text.startswith("got [object Promise]") and "turned a promise into text" in text
    text, _ = run_code("const body = await read_file('a');\n'got ' + body", Runner())
    assert "turned a promise into text" not in text


def test_a_reader_chained_without_await_gets_the_parentheses_hint():
    text, trace = run_code("file('a').text().split('\\n')", Runner())
    assert trace["status"] == "error" and "`.text()` returns a promise" in text


def test_calls_the_gate_refused_are_listed_with_their_reason_and_counted():
    def answer(name, args):
        if name == "run_terminal_command":
            return "The user denied it", {"name": name, "status": "error", "kind": "permission_denied"}
        return "From host box:\nok", {"name": name, "status": "done", "host": "box"}

    text, trace = run_code("await read_file('a');\ntry { await sh('rm -r build'); } catch (e) {}\n'went on'", Runner(answer))
    assert text.startswith("went on") and "Calls refused while this ran (1):\n- run_terminal_command rm -r build: The user denied it" in text
    assert {k: trace[k] for k in ("outcome", "calls", "failed_calls", "refused_calls", "lane")} == {
        "outcome": "ok", "calls": 2, "failed_calls": 1, "refused_calls": 1, "lane": "foreground"}
    assert trace["code_chars"] > 0


def test_console_output_comes_apart_from_the_value_and_a_cut_part_names_its_key():
    text, _ = run_code("console.log('note');\n42", Runner())
    assert text.startswith("<result>\n42\n</result>\n<console>\nnote\n</console>\n")
    text, _ = run_code("({big: 'x\\n'.repeat(30000), n: 1})", Runner())
    assert "characters cut from big: slice or search the variable that holds it" in text


def test_an_unattended_run_without_a_timeout_moves_to_the_background_early():
    moves = Moves()

    async def go():
        text, trace = await code_mode.run(json.dumps({"code": "await sleep(2500);\n'late'", "description": "Slow"}),
                                          call=Runner(), kernel=("u", 9, ""), background=moves.background, detach_s=1)
        return text, trace, await moves.jobs["j1"]

    text, trace, (result, ok) = asyncio.run(go())
    assert trace["background"] and "after 1 s" in text and ok and result.startswith("late")


def test_a_chat_switched_off_gets_no_run_code_and_a_call_to_it_is_refused(ssh_host):
    from app import chats, hosts

    hosts.set_settings(ssh_host.uid, agent_coding=True)
    project = make_project(ssh_host.uid, ssh_host.host_id, ssh_host.root)
    thread = chats.create_thread(ssh_host.uid, model="offline", tools=[chat_tools.CODE_OFF], kind="project",
                                 host_id=ssh_host.host_id, project_id=project)
    call = tool_call_frames([("call-1", "run_code", {"code": "1", "description": "Try it"})])

    async def body():
        with fake_provider(call, text_frames("ok")) as provider:
            await run_turn(ssh_host.uid, "look around", thread=thread)
        return provider.bodies

    first, second = run_async(body())
    assert "run_code" not in {t["function"]["name"] for t in first["tools"]}
    assert "run_code" not in first["messages"][0]["content"]
    assert "run_code is off in this chat" in json.dumps(second["messages"])


def _round(h, thread_id, call, session):
    async def go():
        async for item in tool_runner.run_tools(
                [call], user_id=h.uid, allowed_urls=set(), request=_Connected(), completion_i=0, budgets={},
                thread_id=thread_id, loaded=list(agent_catalog.WORKSPACE_NAMES), execute_tool=chat_tools.execute_tool,
                session=session):
            if isinstance(item, list):
                return item

    return asyncio.run(go())


def test_a_picture_read_from_code_is_shown_to_the_model(ssh_host):
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (40, 20), "red").save(out, format="PNG")
    ssh_host.fs.write(f"{ssh_host.root}/shot.png", out.getvalue())
    text, jobs, _ = one_round(ssh_host, "(await read_file('shot.png')).split('\\n')[0]")
    assert text.startswith("Image: PNG, 40×20")
    sent = tool_jobs._tool_messages(jobs)
    assert any(part.get("type") == "image_url" for m in sent if isinstance(m.get("content"), list) for part in m["content"])


def test_a_code_only_agent_calls_the_tools_directly_once_run_code_cannot_run(ssh_host, monkeypatch):
    make_project(ssh_host.uid, ssh_host.host_id, ssh_host.root)
    _, thread_id = new_thread(ssh_host.uid)
    ssh_host.fs.write(f"{ssh_host.root}/a.txt", "hello\n")
    session = {"coding": True, "bound_host_id": ssh_host.host_id, "bound_cwd": ssh_host.root, "run_id": "",
               "code_only": True}
    monkeypatch.setattr(code_mode, "_no_sandbox", True)
    code = {"id": "c1", "type": "function", "function": {"name": "run_code", "arguments": json.dumps(
        {"code": "await read_file('a.txt')", "description": "Read"})}}
    [ran] = _round(ssh_host, thread_id, code, session)
    assert ran.trace["kind"] == "unavailable"
    read = {"id": "c2", "type": "function", "function": {"name": "read_file", "arguments": json.dumps({"path": "a.txt"})}}
    [job] = _round(ssh_host, thread_id, read, session)
    assert job.trace["status"] == "done"
