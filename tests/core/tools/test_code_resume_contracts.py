"""Recovery must describe the code's side effects and honor the child leg's frozen tools."""
import pytest

from app import chat_runs, chat_runtime, chat_store, chats, code_mode
from app.chat_generation.tool_jobs import _provider_snapshot
from tests.core.agents._support import child, coding_user, tool_names, tool_result
from tests.core.helpers import fake_provider, run_async, text_frames, tool_call_frames
from tests.core.runs._support import fake_tools
from tests.core.tools.test_code_mode_runner import one_round, scripted


def _child_checkpoints(host, **kwargs):
    results = {}

    def persist(jobs):
        snapshot = _provider_snapshot([], jobs)
        if jobs[-1].parent and not jobs[0].done:
            results[jobs[-1].done] = tool_result({"messages": snapshot}, jobs[0].call_id)
        elif not jobs[0].done:
            assert snapshot[-1]["role"] == "assistant"

    one_round(host, persist=persist, **kwargs)
    return results[False], results[True]


def test_provider_snapshot_names_the_first_edit_before_it_finishes(ssh_host, monkeypatch):
    scripted(monkeypatch, [("write_file", {"path": "target", "content": "sample"})])
    started, finished = _child_checkpoints(ssh_host)
    assert "write_file target: outcome unknown" in started
    assert "write_file target: done" in finished


def test_provider_snapshot_keeps_the_background_command_id(ssh_host, monkeypatch):
    scripted(monkeypatch, [("run_terminal_command", {"command": "build", "background": True})])

    async def background(name, arguments, **kwargs):
        return "running", {"name": name, "status": "running", "child_id": "job-7", "background": True}

    _, result = _child_checkpoints(ssh_host, execute_tool=background)
    assert "run_terminal_command build: running" in result and "job-7" in result and ": done" not in result


@pytest.mark.parametrize("parent_tools,child_tools,followup", [
    (["code_none"], [], False),
    ([], ["code_none"], True),
    ([], ["code_mixed"], False),
])
@pytest.mark.parametrize("legacy", [False, "scratch", "web_search"])
def test_child_resume_executes_the_mode_in_its_frozen_schema(fresh_db, monkeypatch, parent_tools, child_tools, followup, legacy):
    uid = coding_user()
    thread = chats.create_thread(uid, model="offline", tools=parent_tools)
    parent = chat_store.start_turn(uid, thread["id"], "go", thread["revision"], None)["run"]
    chats.update_thread(uid, thread["id"], tools=child_tools)
    worker = child(uid, thread, parent)
    assert worker["request"]["tools"] == child_tools
    monkeypatch.setattr(code_mode.settings, "code_only_models", ".*")
    scripted(monkeypatch, text="code ran")

    async def stream():
        raw = chat_store.get_run(uid, worker["id"])["request"]
        if legacy == "web_search" and not child_tools and raw.get("prompt_snapshot"):
            raw["prompt_snapshot"]["tools"].append({"type": "function", "function": {"name": "web_search"}})
        if legacy == "scratch" and raw.get("prompt_snapshot"):
            raw["prompt_snapshot"]["tools"].append({"type": "function", "function": {"name": "scratch"}})
            raw["prompt_snapshot"]["system"] += "\nUse the retired `scratch` tool."
        response = await chat_runtime.stream_dashboard_chat(chat_runs.internal_request(uid), {"id": uid}, raw, frozen_context=raw)
        async for _ in response.body_iterator:
            pass

    calls = tool_call_frames([("c", "run_code", {"code": "1", "description": "Check"}), ("r", "read_file", {"path": "sample"})])
    with fake_tools() as direct, fake_provider(text_frames("first"), calls, text_frames("done")) as provider:
        run_async(stream())
        chat_store.finish_run(worker["id"], {"content": "first"}, "cancelled")
        chats.update_thread(uid, thread["id"], tools=parent_tools)
        monkeypatch.setattr(code_mode.settings, "code_only_models", "")
        if followup:
            assert chat_store.message_child(uid, worker["id"], "more") == "continued"
        else:
            chat_store.resume_run(uid, worker["id"])
        run_async(stream())

    first, resumed, result = provider.bodies
    assert first["tools"] == resumed["tools"]
    names = tool_names(resumed)
    assert "scratch" not in names and "`scratch`" not in resumed["messages"][0]["content"]
    assert ("run_code" in names) == ("code_none" not in child_tools)
    assert ("read_file" in names) == bool(child_tools)
    assert ("code ran" in tool_result(result, "c")) == ("run_code" in names)
    assert bool(direct.calls) == ("read_file" in names)
