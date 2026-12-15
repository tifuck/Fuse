"""Generation needs settings, not a full view; only changed recovery state needs a write."""
import json
from unittest.mock import AsyncMock, patch

import pytest

from app import api, chat_runs, chat_runtime, chat_store, chats, code_mode
from tests.core.agents._support import coding_user
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames
from tests.core.threads.test_compaction import _set_window

from ._support import fake_tools, provider_messages, thread_pk, tool_thread
from .test_checkpoints import Statements


async def _stream(uid, raw):
    response = await chat_runtime.stream_dashboard_chat(chat_runs.internal_request(uid), {"id": uid}, raw)
    return [chunk async for chunk in response.body_iterator]


@pytest.mark.parametrize("child", [False, True])
def test_generation_reads_settings_and_meter_without_the_display_or_replay(fresh_db, child):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", context="thread-specific note", tools=[])
    _set_window(uid, thread["id"], 91_234)
    raw = {"model": "offline", "thread_id": thread_pk(uid, thread["id"]), "history_replay": not child,
           "messages": [{"role": "user", "content": "go"}], "agent": {"depth": 1} if child else {}}
    with fake_provider(text_frames("ok")) as provider, patch.object(chat_store, "save_meter"), Statements() as statements:
        frames = run_async(_stream(uid, raw))

    reads = [sql for sql in statements.sql if "FROM `chat_threads`" in sql]
    assert reads and not any("`messages`" in sql or "`retained_history`" in sql for sql in reads)
    assert json.loads(frames[0][6:])["fuse"]["limit"] == 91_234
    body = provider.bodies[0]
    assert "thread-specific note" in body["messages"][0]["content"]
    assert "web_search" not in {tool["function"]["name"] for tool in body.get("tools", [])}


def test_legacy_boot_compaction_still_anchors_before_the_held_user_message(fresh_db):
    uid = quick_user()
    rows = [{"role": role, "content": "detail " * 400} for _ in range(4) for role in ("user", "assistant")]
    rows.append({"role": "user", "content": "keep this request"})
    thread = chats.create_thread(uid, model="offline", messages=rows)
    _set_window(uid, thread["id"], 3_000)
    raw = {"model": "offline", "thread_id": thread_pk(uid, thread["id"]), "messages": rows}
    with fake_provider(text_frames("ok")), patch.object(chat_store, "save_meter"), \
            patch.object(chat_runtime, "_announce"), patch.object(chat_store, "apply_compaction_checkpoint") as saved, \
            patch.object(chat_runtime, "summarize_conversation", new=AsyncMock(return_value="SUMMARY: details")), \
            patch.multiple(chat_runtime.settings, context_auto_compact=True, context_keep_tail=6, context_strategy="summarize"):
        run_async(_stream(uid, raw))

    assert saved.call_args.args[2]["through_message_id"] == thread["messages"][-2]["id"]


def test_tool_round_saves_call_before_execution_and_result_once_before_next_request(fresh_db):
    uid = quick_user()
    before = []

    def answer(name, args):
        before.append(saved.call_args.args[1][-1])
        return "found"

    with fake_tools(answer), fake_provider(tool_call_frames([("c", "web_search", {"query": "q"})]),
                                          text_frames("done")) as provider, \
            patch.object(chat_store, "save_turn_progress", wraps=chat_store.save_turn_progress) as saved:
        _, run = run_async(run_turn(uid, "go", thread=tool_thread(uid)))

    assert run["status"] == "completed"
    snapshots = [c.args[1] for c in saved.call_args_list]
    assert [s[-1]["role"] for s in snapshots] == ["user", "assistant", "tool", "assistant"]
    assert before == [provider.bodies[1]["messages"][-2]]
    assert snapshots[2][-1] == provider.bodies[1]["messages"][-1]
    assert snapshots[-1] == provider_messages(run["id"])


def test_image_decision_changed_in_place_is_saved_even_with_identical_rows(fresh_db):
    uid = quick_user()

    async def invoke(request, user, body, *, image_snapshot, prepared):
        decisions = image_snapshot.setdefault("route", {})
        for decision in ("admit", "admit", "limit"):
            decisions["picture"] = decision
            await prepared()
        return await provider(request, user, body)

    with fake_provider(text_frames("done")) as provider, patch.object(api, "invoke_chat", new=invoke), \
            patch.object(chat_store, "save_turn_progress", wraps=chat_store.save_turn_progress) as saved:
        _, run = run_async(run_turn(uid, "go"))

    assert run["status"] == "completed"
    prompts = [c.kwargs["extra"]["prompt_snapshot"] for c in saved.call_args_list if c.args[1][-1]["role"] == "user"]
    assert [p["images"]["route"]["picture"] for p in prompts if "images" in p] == ["admit", "limit"]


def test_code_edit_keeps_both_recovery_boundaries_before_the_final_result(fresh_db):
    uid = coding_user()
    checkpoints = []

    async def snippet(arguments, *, call, **kwargs):
        await call("read_file", {"path": "source"})
        await call("write_file", {"path": "target", "content": "sample"})
        checkpoints.append(saved.call_args.args[1][-1]["content"])
        return "finished", {"name": "run_code", "status": "done"}

    def answer(name, args):
        if name == "write_file":
            checkpoints.append(saved.call_args.args[1][-1]["content"])
        return "ok"

    calls = tool_call_frames([("c", "run_code", {"code": "return 1", "description": "Copy sample"})])
    with fake_tools(answer), fake_provider(calls, text_frames("done")), patch.object(code_mode, "run", new=snippet), \
            patch.object(code_mode, "available", return_value=True), \
            patch.object(chat_store, "save_turn_progress", wraps=chat_store.save_turn_progress) as saved:
        _, run = run_async(run_turn(uid, "go"))

    assert run["status"] == "completed"
    assert "write_file target: outcome unknown" in checkpoints[0]
    assert "write_file target: done" in checkpoints[1]
