"""A dashboard compact request outlives the HTTP response, not the next tool round."""
import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest

from app import chat_runs, chat_runtime, chat_store, chats
from app.web import chat
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames, tool_call_frames
from tests.core.threads.test_compaction import _long_chat, _stored_checkpoints

from ._support import fake_tools, held_stream, start_run, thread_pk, tool_thread


async def _compact(uid, thread, run_id=None, *, command="compact-1"):
    request = chat_runs.internal_request(uid)
    request.scope["headers"] = [(b"prefer", b"respond-async")]
    raw = {"expected_revision": thread["revision"], "command_id": command, "instructions": "keep errors"}
    if run_id:
        raw["run_id"] = run_id
    with patch.object(chat, "_chat_auth", return_value=({"id": uid}, None)), \
            patch.object(chat, "_json_object", new=AsyncMock(return_value=raw)):
        response = await chat.chat_compact(request, thread["id"])
    assert response.status_code == 202
    return json.loads(response.body)


@pytest.mark.parametrize("cancel", [False, True])
def test_manual_compact_at_next_tool_even_with_auto_off(fresh_db, cancel):
    uid = quick_user()
    thread = tool_thread(uid)
    pk = thread_pk(uid, thread["id"])

    async def scenario():
        tools.hold()
        _, run, task = await start_run(uid, "check", thread)
        await tools.started.wait()
        try:
            assert (await _compact(uid, thread, run["id"]))["queued"]
            assert chat_runtime.compacting(uid, pk)
            if cancel:
                assert chat_runtime.cancel_compaction(uid, pk)
            summary.assert_not_awaited()
        finally:
            tools.gate.set()
            await task
        assert not chat_runtime.compacting(uid, pk)
        assert chat_store.get_run(uid, run["id"])["status"] == "completed"

    with patch.object(chat_runtime.settings, "context_auto_compact", False), \
            patch.object(chat_runtime, "_announce"), fake_tools() as tools, \
            patch.object(chat_runtime, "summarize_conversation", new=AsyncMock(return_value="HANDOFF")) as summary, \
            fake_provider(tool_call_frames([("c", "web_search", {"query": "q"})]), text_frames("done")) as provider:
        run_async(scenario())
    assert len(provider.bodies) == 2
    if cancel:
        summary.assert_not_awaited()
        assert provider.bodies[1]["messages"][-1]["role"] == "tool"
    else:
        summary.assert_awaited_once()
        assert summary.await_args.args[3][-1]["role"] == "tool"
        assert "keep errors" in summary.await_args.args[4]
        assert "HANDOFF" in str(provider.bodies[1]["messages"])
        assert [c["trigger"] for c in _stored_checkpoints(uid, thread["id"])] == ["manual"]


def test_manual_compact_accepts_one_completed_tool_exchange(fresh_db):
    uid = quick_user()
    thread = tool_thread(uid)
    with fake_tools(), fake_provider(tool_call_frames([("c", "web_search", {"query": "evidence"})]), text_frames("done")):
        run_async(run_turn(uid, "check", thread=thread))
    thread = chats.get_thread(uid, thread["id"])
    request = chat_runs.internal_request(uid)
    raw = {"expected_revision": thread["revision"], "command_id": "compact-short"}
    with patch.object(chat, "_chat_auth", return_value=({"id": uid}, None)), \
            patch.object(chat, "_json_object", new=AsyncMock(return_value=raw)), \
            patch.object(chat_runtime, "summarize_conversation", new=AsyncMock(return_value="HANDOFF")) as summary:
        response = run_async(chat.chat_compact(request, thread["id"]))
    assert json.loads(response.body)["compacted"]
    assert any(row["role"] == "tool" for row in summary.await_args.args[3])


def test_final_text_without_another_tool_compacts_once_after_settlement(fresh_db):
    uid = quick_user()
    thread = _long_chat(uid)

    async def scenario():
        held.arm()
        _, run, worker = await start_run(uid, "continue", thread)
        await held.sent.wait()
        try:
            assert (await _compact(uid, thread, run["id"]))["queued"]
            summary.assert_not_awaited()
        finally:
            held.release.set()
            await worker
        await asyncio.gather(*chat_runtime.manual_tasks())

    with patch.object(chat_runtime, "_announce"), held_stream("final reply") as held, \
            patch.object(chat_runtime, "summarize_conversation", new=AsyncMock(return_value="HANDOFF")) as summary:
        run_async(scenario())
    summary.assert_awaited_once()
    assert "final reply" in str(summary.await_args.args[3])
    assert len(_stored_checkpoints(uid, thread["id"])) == 1


def test_cancel_in_flight_discards_even_a_late_summary(fresh_db):
    uid = quick_user()
    thread = _long_chat(uid)
    key = (uid, thread_pk(uid, thread["id"]))

    async def scenario():
        started = asyncio.Event()

        async def slow(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return "LATE HANDOFF"

        with patch.object(chat_runtime, "summarize_conversation", slow), patch.object(chat_runtime, "_announce") as events, \
                patch.object(chat_runs, "schedule_wake"), patch.object(chat, "_chat_auth", return_value=({"id": uid}, None)):
            async with asyncio.timeout(5):
                await _compact(uid, thread)
                await started.wait()
                response = await chat.chat_compact_cancel(chat_runs.internal_request(uid), thread["id"])
                assert json.loads(response.body)["cancelled"]
                await asyncio.gather(*chat_runtime.manual_tasks())
                assert not chat_runtime.compacting(*key)
                assert events.call_args.kwargs == {"reason": "cancelled"}

    run_async(scenario())
    current = chats.get_thread(uid, thread["id"])
    assert current["messages"] == thread["messages"]
    assert current["revision"] == thread["revision"]
    assert not _stored_checkpoints(uid, thread["id"])


def test_boot_handoff_that_frees_no_space_is_not_immediately_recompacted(fresh_db):
    uid = quick_user()
    with patch.object(chat_runtime.context_meter, "should_auto_compact", return_value=True), \
            patch.object(chat_runtime, "_announce"), fake_provider(text_frames("done")), \
            patch.object(chat_runtime, "_compact_current", wraps=chat_runtime._compact_current) as compact, \
            patch.object(chat_runtime, "summarize_conversation", new=AsyncMock(return_value="detail " * 6000)) as summary:
        _, run = run_async(run_turn(uid, "continue", thread=_long_chat(uid)))
    assert run["status"] == "completed"
    compact.assert_awaited_once()
    summary.assert_awaited_once()


@pytest.mark.parametrize("success", [True, False])
def test_slow_manual_summary_returns_before_provider_and_clears_status(fresh_db, success):
    uid = quick_user()
    thread = _long_chat(uid)
    key = (uid, thread_pk(uid, thread["id"]))

    async def scenario():
        started, release, ended = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def slow(*args, **kwargs):
            started.set()
            await release.wait()
            return "HANDOFF" if success else ""

        def announce(key, on, **outcome):
            if not on:
                assert bool(outcome.get("error")) != success
                ended.set()

        with patch.object(chat_runtime, "summarize_conversation", new=AsyncMock(side_effect=slow)) as summary, \
                patch.object(chat_runtime, "_announce", announce), \
                patch.object(chat_runs, "schedule_wake"):
            async with asyncio.timeout(5):
                assert (await _compact(uid, thread))["compacting"]
                await started.wait()
                assert chat_runtime.compacting(*key)
                # Another click after a gateway timeout has a fresh command id.
                assert (await _compact(uid, thread, command="compact-2"))["compacting"]
                release.set()
                await ended.wait()
                assert not chat_runtime.compacting(*key)
                summary.assert_awaited_once()
        assert bool(_stored_checkpoints(uid, thread["id"])) == success

    run_async(scenario())
