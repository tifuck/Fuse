"""Queued turn admission and compaction across concurrent requests."""
from unittest.mock import patch

import pytest

from app import chat_queue, chat_runs, chats
from tests.core.helpers import fake_provider, quick_user, run_async

from ._support import pk, runs_of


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
