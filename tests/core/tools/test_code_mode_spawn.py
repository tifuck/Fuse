"""Direct and JavaScript delegation through durable turns with a scripted provider."""
import asyncio
import json
import re

import pytest

from app import chat_store, chat_tools, chats, code_mode
from app.chat_generation import tool_runner
from tests.core.agents._support import child, children, coding_user, parent_and_thread, routed_provider, tool_names, tool_result
from tests.core.helpers import run_async, run_turn, text_frames, tool_call_frames
from tests.core.tools.test_code_mode import _Connected


@pytest.mark.parametrize("mode,helper", [
    ("code_none", False), ("code_only", False), ("code_only", True),
    ("code_mixed", False), ("code_mixed", True),
])
def test_spawn_and_resume_in_each_tool_mode(fresh_db, monkeypatch, mode, helper):
    uid = coding_user()
    monkeypatch.setattr(code_mode.settings, "code_only_models", "^offline$")
    thread = chats.create_thread(uid, model="offline", tools=[mode])

    def spawn(call_id, **args):
        if helper:
            code = f"await spawn_subagent({json.dumps(args)})"
            return tool_call_frames([(call_id, "run_code", {"code": code, "description": "Delegate parser review"})])
        return tool_call_frames([(call_id, "spawn_subagent", args)])

    def resume(body):
        result = tool_result(body, "retry" if len(attempts) > 1 else "start")
        task_id = re.search(r'<task id="([^"]+)"', result).group(1)
        return spawn("again", task_id=task_id, prompt="check the lexer")

    start = spawn("start", description="Audit the parser", prompt="check the parser", subagent_type="explore")
    attempts = [start]
    if mode == "code_only" and not helper:
        # A direct attempt must be rejected without starting a second child.
        helper = True
        attempts.append(spawn("retry", description="Audit the parser", prompt="check the parser", subagent_type="explore"))
    with routed_provider(delegate=[*attempts, resume, text_frames("done")],
                         **{"check the parser": [text_frames("parser OK"), text_frames("lexer OK")]}) as provider:
        _, run = run_async(run_turn(uid, "delegate", thread=thread))
    assert run["status"] == "completed" and len(children(uid, run["thread_id"])) == 1
    first, *steps, last = provider.bodies["delegate"]
    if len(attempts) > 1:
        assert "call it inside run_code" in tool_result(steps[0], "start")
    assert "lexer OK" in tool_result(last, "again")
    system = first["messages"][0]["content"]
    assert {"code_none": "Tools only", "code_only": "Code only", "code_mixed": "Code + tools"}[mode] in system
    assert "100,000" in system and "400,000" in system and "`scratch`" not in system
    assert ("run_code" in tool_names(first)) == (mode != "code_none")
    if mode == "code_only":
        assert tool_names(first) == {"run_code", "write_file", "search_replace"}
        assert "spawn_subagent" in first["tools"][0]["function"]["description"]
        assert "Prefer direct" not in system
    else:
        spec = next(t["function"] for t in first["tools"] if t["function"]["name"] == "spawn_subagent")
        assert spec["parameters"]["required"] == ["prompt"] and "scratch" not in spec["parameters"]["properties"]
        assert spec["parameters"]["properties"]["prompt"]["maxLength"] == chats.CONTENT_MAX
    child, resumed = provider.bodies["check the parser"]
    for body in (first, child, resumed):
        assert "scratch" not in tool_names(body)
    assert "spawn_subagent" not in tool_names(resumed)
    if mode == "code_only":
        assert tool_names(child) == tool_names(resumed) == {"run_code"}
    messages = [m["content"] for m in resumed["messages"] if m["role"] != "system"]
    assert messages[0].startswith("check the parser") and messages[1] == "parser OK"
    assert messages[2].startswith("check the lexer")


@pytest.mark.parametrize("only", [True, False])
def test_live_followup_from_code_does_not_queue_an_oversized_prefix(fresh_db, only):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    worker = child(uid, thread, parent)
    args = {"task_id": worker["id"]}
    code = (f"const target = {json.dumps(args)};\n"
            'try { await spawn_subagent({...target, prompt: "x".repeat(100001)}); } catch (e) { log(e.message); }\n'
            'await spawn_subagent({...target, prompt: "check the lexer"})')

    async def run():
        call = {"id": "steer", "function": {"name": "run_code", "arguments": json.dumps({"code": code, "description": "Steer review"})}}
        async for item in tool_runner.run_tools(
                [call], user_id=uid, user={"id": uid}, allowed_urls=set(), request=_Connected(), completion_i=0,
                budgets={}, thread_id=parent["thread_id"], parent_run_id=parent["id"], coding=True, loaded=[],
                session={"coding": True, "run_id": parent["id"], "code_only": only, "allow_spawn": True},
                execute_tool=chat_tools.execute_tool):
            if isinstance(item, list):
                return item[0].text

    result = asyncio.run(run())
    assert "100,000" in result and "Follow-up queued" in result
    pending, = chat_store.get_run(uid, worker["id"])["request"]["agent"]["pending_followups"]
    assert pending["text"] == "check the lexer"
    assert chat_store.take_followups(worker["id"]) == [f"(followup:{pending['id']}) check the lexer"]


@pytest.mark.parametrize("size,helper", [(100_001, False), (100_001, True), (400_001, False), (400_001, True)])
def test_oversized_spawn_returns_limits_without_creating_a_child(fresh_db, size, helper):
    uid = coding_user()
    if helper:
        code = 'await spawn_subagent({description:"Review", prompt:"x".repeat(%d)})' % size
        call = ("start", "run_code", {"code": code, "description": "Delegate parser review"})
    else:
        call = ("start", "spawn_subagent", {"description": "Review", "prompt": "x" * size})
    with routed_provider(delegate=[tool_call_frames([call]), text_frames("done")]) as provider:
        _, run = run_async(run_turn(uid, "delegate"))
    assert run["status"] == "completed" and not children(uid, run["thread_id"])
    error = tool_result(provider.bodies["delegate"][1], "start")
    assert "100,000" in error and "path" in error
    if size > 400_000:
        assert "400,000" in error
