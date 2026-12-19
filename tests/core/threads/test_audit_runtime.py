"""Queued turn admission and compaction across concurrent requests."""
import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app import chat_queue, chat_runs, chat_runtime, chat_store, chats, context_compact, context_meter
from tests.core.helpers import fake_provider, quick_user, run_async, run_turn, text_frames

from ._support import pk, runs_of
from .test_compaction import OLD, _long_chat, _set_window, _stored_checkpoints


def test_stop_holds_an_item_already_selected_by_the_wake(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    tid = pk(uid, thread["id"])
    item = {"id": "q", "text": "wait for me"}
    select = chat_queue.next_item

    def select_then_stop(*args):
        selected = select(*args)
        if selected:
            chat_queue.hold(uid, tid)
        return selected

    with patch.object(chat_queue, "next_item", select_then_stop), fake_provider() as provider:
        assert run_async(chat_runs.queue_message(uid, tid, item)) == (False, True)
    assert not provider.bodies and not runs_of(uid, thread["id"])
    assert chat_queue.put(uid, tid, item) is True
    assert chat_queue.put(uid, tid, item, release=True) is False
    assert select(uid, tid)["id"] == item["id"]


def test_a_cancel_tombstone_is_not_a_turn_receipt(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    tid = pk(uid, thread["id"])
    chat_queue.delete(uid, tid, "gone")
    with pytest.raises(chats.ChatValidationError, match="cancelled") as refused:
        run_async(chat_runs.queue_message(uid, tid, {"id": "gone", "text": "late"}, release=True))
    assert refused.value.status_code == 409
    assert not runs_of(uid, thread["id"])


def test_cancel_stops_both_summaries_of_the_same_chat():
    key = (1, 2)

    async def scenario():
        started = [asyncio.Event(), asyncio.Event()]
        release = asyncio.Event()

        async def summary(event):
            event.set()
            await release.wait()

        tasks = [asyncio.create_task(chat_runtime.cancellable_compaction(key, summary(event))) for event in started]
        for event in started:
            await event.wait()
        assert chat_runtime.cancel_compaction(*key)
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert all(isinstance(result, chat_runtime.CompactionCancelled) for result in results)
        assert not chat_runtime.compacting(*key)

    with patch.object(chat_runtime, "_announce") as announce:
        run_async(scenario())
    assert [call.args for call in announce.call_args_list] == [(key, True), (key, False)]


def test_a_failed_checkpoint_retries_with_its_transcript_before_finalization(fresh_db):
    uid = quick_user()
    thread = _long_chat(uid)
    _set_window(uid, thread["id"], 3000)
    with patch.multiple(chat_runtime.settings, context_auto_compact=True, context_keep_tail=6, context_strategy="summarize"), \
            patch.object(chat_runtime, "_announce"), patch.object(chat_store, "apply_compaction_checkpoint", side_effect=OSError()), \
            patch.object(chat_runtime, "summarize_conversation", new=AsyncMock(return_value="SUMMARY: saved")), \
            fake_provider(text_frames("done"), text_frames("next")) as provider:
        _, run = run_async(run_turn(uid, "carry on", thread=chats.get_thread(uid, thread["id"])))
        assert run["status"] == "completed"
        _set_window(uid, thread["id"], 1_000_000)
        run_async(run_turn(uid, "again", thread=chats.get_thread(uid, thread["id"])))
    checkpoints = _stored_checkpoints(uid, thread["id"])
    assert [(cp["summary"], cp["display_through_id"]) for cp in checkpoints] == [("SUMMARY: saved", run["message_id"])]
    sent = str(provider.bodies[1]["messages"])
    assert "SUMMARY: saved" in sent and OLD not in sent
    late = context_compact.make_checkpoint(summary="obsolete", strategy="summarize", trigger="auto", provider=True)
    chat_store.apply_compaction_checkpoint(uid, thread["id"], late, run_id=run["id"])
    assert _stored_checkpoints(uid, thread["id"]) == checkpoints


def test_compaction_after_a_steer_keeps_the_whole_reply_below_the_steer(fresh_db):
    uid = quick_user()
    thread = _long_chat(uid)

    def first(_body):
        chat_store.steer_turn(uid, thread["id"], "also this", "steer")
        return text_frames("the first reply is longer")

    with patch.multiple(chat_runtime.settings, context_keep_tail=6, context_strategy="summarize"), \
            patch.object(chat_runtime, "_announce"), patch.object(context_meter, "should_compact", return_value=True), \
            patch.object(context_meter, "should_auto_compact", side_effect=[False, False, True]), \
            patch.object(chat_runtime, "summarize_conversation", new=AsyncMock(return_value="SUMMARY: steered")), \
            fake_provider(first, text_frames("yes")):
        _, run = run_async(run_turn(uid, "first", thread=thread))
    assert run["status"] == "completed"
    messages = chats.get_thread(uid, thread["id"])["messages"]
    assert [m["content"] for m in messages[-3:]] == ["the first reply is longer", "also this", "yes"]
    assert messages[-1]["segments"][0]["kind"] == "compaction"
