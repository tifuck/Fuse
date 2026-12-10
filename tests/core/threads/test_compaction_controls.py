"""A chat's own auto-compact choice, cancelling a compaction in flight, and
where a compacted chat's view starts (the handoff as the model reads it)."""
import asyncio

import pytest

from app import chat_runtime, chat_store, chat_tx, chat_views, chats, context_compact, context_meter
from tests.core.helpers import quick_user, run_async


@pytest.fixture(autouse=True)
def announced(monkeypatch):
    calls = []
    monkeypatch.setattr(chat_runtime, "_announce", lambda key, on: calls.append((key, on)))
    return calls


def _rows(*ids, handoff_in=None):
    rows = []
    for n, ident in enumerate(ids):
        row = {"id": ident, "role": "user" if n % 2 == 0 else "assistant", "content": ident}
        if ident == handoff_in:
            row["segments"] = [{"type": "marker", "kind": "compaction", "text": "Context compacted", "summary": "S"}]
        rows.append(row)
    return rows


def _state(**checkpoint):
    return {"checkpoints": [{"summary": "SUMMARY: timer added", "strategy": "summarize", **checkpoint}]}


def test_a_compacted_chat_opens_on_the_handoff_as_the_model_reads_it():
    cut = chat_views.compaction_cut(_rows("a", "b", "c", "d"), _state(through_message_id="b", trigger="manual"))

    assert cut == {"id": "b", "include": False,
                   "summary": context_compact.COMPACT_PREAMBLE + "SUMMARY: timer added"}


def test_a_mid_turn_auto_compact_keeps_its_reply_before_the_handoff_lands():
    # Published before the reply holds the handoff marker: the reply stays in
    # view and no banner doubles the handoff it is about to show.
    cut = chat_views.compaction_cut(_rows("a", "b", "c", "d"),
                                    _state(provider=True, display_through_id="d", trigger="auto"))

    assert cut == {"id": "d", "include": True, "summary": ""}


def test_a_boot_compact_shows_the_handoff_once_in_its_reply():
    cut = chat_views.compaction_cut(_rows("a", "b", "c", "d", handoff_in="d"),
                                    _state(through_message_id="b", trigger="auto"))

    assert cut == {"id": "b", "include": False, "summary": ""}


def test_a_chats_own_auto_compact_choice_outranks_the_settings():
    cfg = context_meter.config()
    assert context_compact.auto_compact(context_compact.parse_state({})) == (cfg.auto, cfg.auto_ratio)
    state = context_compact.parse_state({"auto_compact": False, "auto_compact_at": 0.6})
    assert context_compact.auto_compact(state) == (False, 0.6)
    # Out of range or not a number: the settings' threshold.
    assert context_compact.parse_state({"auto_compact_at": 0.99})["auto_compact_at"] is None
    assert context_compact.parse_state({"auto_compact_at": True})["auto_compact_at"] is None

    assert not context_meter.should_auto_compact(99_000, 100_000, enabled=False)
    assert context_meter.should_auto_compact(65_000, 100_000, auto_ratio=0.6, enabled=True)
    assert not context_meter.should_auto_compact(65_000, 100_000, auto_ratio=0.9, enabled=True)


def test_the_choice_is_saved_on_the_chat(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", messages=[{"role": "user", "content": "hi"}])

    assert chat_store.save_auto_compact(uid, thread["id"], auto=False, at=0.7) == (False, 0.7)
    assert context_compact.auto_compact(chat_store.load_compaction(uid, thread["id"])) == (False, 0.7)
    compaction = chats.get_thread(uid, thread["id"])["compaction"]
    assert (compaction["auto_compact"], compaction["auto_compact_at"]) == (False, 0.7)
    assert chat_store.save_auto_compact(uid, thread["id"], auto=None, at=None) == (None, None)
    assert chat_store.save_auto_compact(quick_user("other@core.test"), thread["id"], auto=True, at=0.8) is None


def test_undo_drops_the_latest_compaction(fresh_db):
    uid = quick_user()
    rows = []
    for n in range(4):
        rows += [{"role": "user", "content": f"question {n}"}, {"role": "assistant", "content": f"answer {n}"}]
    thread = chats.create_thread(uid, model="offline", messages=rows)
    prepared = chat_store.prepare_compact(uid, thread["id"], thread["revision"], "cmp-undo")
    checkpoint = context_compact.make_checkpoint(summary="SUMMARY: four answers", through_message_id=thread["messages"][-1]["id"],
                                                 strategy="summarize", trigger="manual")
    view = chat_store.finish_compact(uid, thread["id"], checkpoint, command_id="cmp-undo",
                                     fingerprint=prepared["fingerprint"], expected_revision=thread["revision"])
    assert chats.get_thread(uid, thread["id"]).get("context_cut")

    undone = chat_store.undo_compact(uid, thread["id"], view["revision"])

    assert undone["compaction"]["checkpoints"] == [] and not undone.get("context_cut")
    assert len(undone["messages"]) == 8
    with pytest.raises(chats.ChatValidationError):
        chat_store.undo_compact(uid, thread["id"], undone["revision"])


def test_a_compaction_in_flight_can_be_cancelled():
    async def scenario():
        started = asyncio.Event()

        async def summary():
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(chat_runtime.cancellable_compaction((1, 7), summary()))
        await started.wait()
        assert chat_runtime.cancel_compaction(1, 7)
        with pytest.raises(chat_runtime.CompactionCancelled):
            await task
        assert not chat_runtime.cancel_compaction(1, 7)

    run_async(scenario())


def test_a_compaction_in_flight_shows_on_the_chats_pages_until_it_ends(announced):
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()

        async def summary():
            started.set()
            await release.wait()
            return {"summary": "S"}

        task = asyncio.create_task(chat_runtime.cancellable_compaction((1, 9), summary()))
        await started.wait()
        assert chat_runtime.compacting(1, 9) and not chat_runtime.compacting(1, 10)
        assert announced == [((1, 9), True)]
        release.set()
        assert await task == {"summary": "S"}
        assert not chat_runtime.compacting(1, 9)
        assert announced == [((1, 9), True), ((1, 9), False)]

    run_async(scenario())


def test_the_pages_hear_which_chat_is_compacting(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", messages=[{"role": "user", "content": "hi"}])

    chat_runtime._publish_compacting(uid, chats.resolve_thread_pk(uid, thread["id"]), True)

    heard = [(e["thread_id"], e["payload"]) for e in chat_tx.events_after(uid, 0) if e["type"] == "compaction.running"]
    assert heard == [(thread["id"], {"compacting": True})]


def test_stopping_the_run_is_not_read_as_a_cancelled_compaction():
    async def scenario():
        started = asyncio.Event()

        async def summary():
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(chat_runtime.cancellable_compaction((1, 8), summary()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not chat_runtime.cancel_compaction(1, 8)

    run_async(scenario())
