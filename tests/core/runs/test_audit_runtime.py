"""Stop only owns the leg on which the cancellation was requested."""
import asyncio
from unittest.mock import patch

import pytest

from app import chat_runs, chat_store, chats, db
from tests.core.helpers import quick_user, run_async


def _resumable(uid):
    thread = chats.create_thread(uid, model="offline", tools=[])
    run = chat_store.start_turn(uid, thread["id"], "go", thread["revision"], None)["run"]
    chat_store.save_turn_progress(run["id"], run["request"]["messages"])
    return run["id"]


@pytest.mark.parametrize("stop", [chat_runs.cancel_wait, chat_runs.interrupt_wait])
def test_continue_during_grace_period_is_not_aborted(fresh_db, stop):
    uid = quick_user()
    ident = _resumable(uid)

    async def resume_while_waiting(ids, timeout):
        assert ident in ids
        chat_store.finish_run(ident, {"content": "first"}, "cancelled")
        chat_store.resume_run(uid, ident)

    with patch.object(chat_runs, "_await_tasks", resume_while_waiting):
        run_async(stop(uid, ident))
    resumed = chat_store.get_run(uid, ident)
    assert resumed["status"] == "queued" and not resumed["cancel_requested"]


def test_a_stale_reaper_scan_neither_signals_nor_aborts_the_resumed_worker(fresh_db):
    uid = quick_user()
    ident = _resumable(uid)
    chat_store.request_cancel(uid, ident)
    stale = db.fetchone("SELECT id,cancel_requested,cancel_requested_at,updated_at,resume_count FROM chat_runs WHERE id=?", (ident,))
    chat_store.finish_run(ident, {"content": "first"}, "cancelled")
    chat_store.resume_run(uid, ident)

    async def scenario():
        task = asyncio.create_task(asyncio.Event().wait())
        try:
            with patch.dict(chat_runs._tasks, {ident: task}), patch.object(chat_runs, "cancel") as cancel:
                with patch.object(chat_runs, "FORCE_CANCEL_SECONDS", float("inf")):
                    await asyncio.to_thread(chat_runs._reap_one, stale)
                with patch.object(chat_runs, "FORCE_CANCEL_SECONDS", 0):
                    await asyncio.to_thread(chat_runs._reap_one, stale)
                cancel.assert_not_called()
                assert not getattr(task, "_fuse_disowned", False)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    run_async(scenario())
    assert chat_store.get_run(uid, ident)["status"] == "queued"
