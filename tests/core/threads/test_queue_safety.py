"""Queue cancellation, resume and compaction at their commit boundaries."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app import (chat_checkpoint, chat_children, chat_queue, chat_recovery, chat_runs,
                 chat_store, chat_tx, chats, context_compact, db)
from tests.core.helpers import fake_provider, quick_user, run_async, text_frames

from ._support import pk, runs_of, settle
from .test_lock_order import _race
from .test_queue import _busy_thread


def test_cancel_wins_after_the_wake_selected_the_item(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    tid = pk(uid, thread["id"])
    item = {"id": "q", "text": "never send"}
    chat_queue.put(uid, tid, item)
    select = chat_queue.next_item

    def select_then_cancel(*args):
        selected = select(*args)
        if selected:
            chat_queue.delete(uid, tid, selected["id"])
        return selected

    with patch.object(chat_queue, "next_item", select_then_cancel), fake_provider() as provider:
        assert run_async(chat_runs.start_queued(uid, tid)) is None
    assert not provider.bodies and not runs_of(uid, thread["id"])
    assert chat_queue.put(uid, tid, item, release=True) is None
    assert chat_queue.next_item(uid, tid) is None


def test_cancel_committed_after_admission_read_rolls_back_the_turn(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    tid = pk(uid, thread["id"])
    chat_queue.put(uid, tid, {"id": "q", "text": "one"})

    def start():
        with pytest.raises(chats.ChatValidationError) as refused:
            chat_store.start_turn(uid, tid, "one", None, chat_queue.command_id("q"))
        assert refused.value.status_code == 409

    _race(start, (chat_tx, "command"), lambda: chat_queue.delete(uid, tid, "q"), after=True)
    assert not runs_of(uid, thread["id"])
    assert chats.get_thread(uid, tid)["messages"] == []


def test_cancel_before_the_first_mirror_is_durable_and_idempotent(fresh_db):
    uid = quick_user()
    thread, _ = _busy_thread(uid)
    tid = pk(uid, thread["id"])
    chat_queue.delete(uid, tid, "q")
    chat_queue.delete(uid, tid, "q")
    assert chat_queue.put(uid, tid, {"id": "q", "text": "late"}) is None
    assert not chat_queue.pending_threads()


def test_cancel_cannot_claim_a_committed_turn(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    tid = pk(uid, thread["id"])
    command = chat_queue.command_id("q")
    chat_store.start_turn(uid, tid, "sent", None, command)
    with pytest.raises(chats.ChatValidationError) as refused:
        chat_queue.delete(uid, tid, "q")
    assert refused.value.status_code == 409
    assert chat_store.start_turn(uid, tid, "sent", None, command)["idempotent"]


def test_browser_copy_after_receipt_pruning_needs_explicit_release(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    tid = pk(uid, thread["id"])
    old = datetime.now(timezone.utc) - timedelta(days=chat_tx.COMMAND_RECEIPT_DAYS + 1)
    db.execute("UPDATE chat_threads SET created_at=? WHERE id=?", (old.strftime("%Y-%m-%dT%H:%M:%SZ"), tid))
    item = {"id": "q", "text": "already sent", "created": int(old.timestamp() * 1000)}
    run = chat_store.start_turn(uid, tid, item["text"], None, chat_queue.command_id("q"))["run"]
    chat_store.finish_run(run["id"], {"content": "done"}, "completed")
    db.execute("DELETE FROM schema_meta WHERE key=?", (chat_tx._RECEIPT_MARK,))
    chat_tx.prune_command_receipts(old)
    assert chat_tx.prune_command_receipts() > 0
    assert run_async(chat_runs.queue_message(uid, tid, item)) == (False, True)
    assert chat_queue.next_item(uid, tid) is None
    assert len(runs_of(uid, tid)) == 1
    assert chat_queue.put(uid, tid, item, release=True) is False


def test_releasing_a_root_slot_wakes_another_threads_queue_without_a_sweep(fresh_db, monkeypatch):
    uid = quick_user()
    _, run = _busy_thread(uid)
    waiting = chats.create_thread(uid, model="offline")
    tid = pk(uid, waiting["id"])
    monkeypatch.setattr(chat_children, "LIVE_ROOT_RUNS", 1)
    monkeypatch.setattr(chat_runs, "_capacity_waiters", {})

    async def scenario():
        assert await chat_runs.queue_message(uid, tid, {"id": "q", "text": "first"}) == (False, False)
        assert not runs_of(uid, tid)
        await chat_runs.start(chat_runs.internal_request(uid), {"id": uid}, run)
        await settle()

    with fake_provider(text_frames("finished"), text_frames("next")):
        run_async(scenario())
    assert [r["status"] for r in runs_of(uid, tid)] == ["completed"]
    assert not chat_runs._capacity_waiters and not chat_queue.pending_threads()


def test_capacity_sweep_retries_even_the_first_turn(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    tid = pk(uid, thread["id"])

    async def scenario():
        with patch.object(chat_children, "LIVE_ROOT_RUNS", 0):
            assert await chat_runs.queue_message(uid, tid, {"id": "q", "text": "first"}) == (False, False)
        assert not runs_of(uid, tid)
        chat_runs.sweep_wakes()
        await settle()

    with fake_provider(text_frames("done")):
        run_async(scenario())
    assert [r["status"] for r in runs_of(uid, tid)] == ["completed"]
    assert not chat_queue.pending_threads()


def _stopped_steer(uid):
    thread, run = _busy_thread(uid)
    chat_checkpoint.checkpoint(run["id"], {"content": "before"}, [])
    chat_store.steer_turn(uid, thread["id"], "also this", "steer-1")
    chat_checkpoint.save_turn_progress(run["id"], [*run["request"]["messages"], {"role": "user", "content": "also this (steer:steer-1)"}])
    chat_children.seal_steer_display(run["id"], ["steer-1"])
    chat_store.finish_run(run["id"], {"content": "before, after"}, "cancelled")
    return thread["id"], run["id"]


@pytest.mark.parametrize("pruned", [False, True])
def test_resume_accepts_an_unchanged_steered_turn(fresh_db, pruned):
    uid = quick_user()
    _, run_id = _stopped_steer(uid)
    if pruned:
        db.execute("DELETE FROM chat_commands WHERE user_id=? AND command_id=?", (uid, "steer-1"))
    assert chat_store.resume_run(uid, run_id)["status"] == "queued"


@pytest.mark.parametrize("index", [0, 1, 2, 3], ids=["initial", "split-reply", "steer", "tail"])
def test_resume_rechecks_the_whole_steered_turn_after_admission(fresh_db, index):
    uid = quick_user()
    thread, run_id = _stopped_steer(uid)
    messages = [{k: m[k] for k in ("id", "role", "content")} for m in chats.get_thread(uid, thread)["messages"]]
    assert [m["content"] for m in messages] == ["first", "before", "also this", ", after"]
    messages[index]["content"] = "changed"
    admit = chat_recovery._check_resume_admission

    def admit_then_edit(*args):
        admit(*args)
        chats.update_thread(uid, thread, messages=messages)

    with patch.object(chat_recovery, "_check_resume_admission", admit_then_edit):
        with pytest.raises(chats.ChatValidationError, match="edited") as refused:
            chat_store.resume_run(uid, run_id)
    assert refused.value.status_code == 409
    assert chat_store.get_run(uid, run_id)["status"] == "cancelled"


@pytest.mark.parametrize("action", ["finish", "live", "undo"])
def test_compaction_keeps_non_revisioned_settings_saved_after_its_read(fresh_db, action):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", messages=[{"role": "user", "content": "hello"}])
    tid = thread["id"]
    checkpoint = context_compact.make_checkpoint(summary="summary", through_message_id=thread["messages"][0]["id"],
                                                 strategy="summarize", trigger="manual")
    if action == "undo":
        chat_checkpoint.apply_compaction_checkpoint(uid, tid, checkpoint)
    read = chat_checkpoint._compaction_row

    def read_then_save(*args):
        result = read(*args)
        chat_checkpoint.save_auto_compact(uid, tid, auto=False, at=0.7)
        return result

    with patch.object(chat_checkpoint, "_compaction_row", read_then_save):
        if action == "finish":
            chat_store.finish_compact(uid, tid, checkpoint, command_id=None, fingerprint="x")
        elif action == "live":
            chat_checkpoint.apply_compaction_checkpoint(uid, tid, checkpoint)
        else:
            chat_store.undo_compact(uid, tid)
    state = chat_store.load_compaction(uid, tid)
    assert context_compact.auto_compact(state) == (False, 0.7)
    assert len(state["checkpoints"]) == (0 if action == "undo" else 1)
