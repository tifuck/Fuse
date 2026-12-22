"""Composer drafts: capped per user, and deleting a chat deletes its draft."""
import pytest

from app import chat_drafts, chat_tx, chats
from app.chat_schema import ChatValidationError
from tests.core.helpers import quick_user

from .test_lock_order import _race


def test_a_new_draft_past_the_cap_is_refused_but_existing_ones_still_save(fresh_db, monkeypatch):
    monkeypatch.setattr(chat_drafts, "DRAFTS_MAX", 2)
    uid = quick_user()
    chat_drafts.set_draft(uid, "stash:a", "one")
    chat_drafts.set_draft(uid, "stash:b", "two")
    with pytest.raises(ChatValidationError, match="too many saved drafts"):
        chat_drafts.set_draft(uid, "stash:c", "three")
    chat_drafts.set_draft(uid, "stash:a", "one, edited")
    chat_drafts.set_draft(uid, "stash:b", "")
    chat_drafts.set_draft(uid, "stash:c", "three")
    assert chat_drafts.list_drafts(uid) == {"stash:a": "one, edited", "stash:c": "three"}


def test_deleting_a_chat_deletes_its_draft(fresh_db):
    uid = quick_user()
    gone, kept = chats.create_thread(uid, model="offline"), chats.create_thread(uid, model="offline")
    for thread in (gone, kept):
        chat_drafts.set_draft(uid, thread["id"], "unsent")
    assert chats.delete_thread(uid, gone["id"])
    assert chat_drafts.list_drafts(uid) == {kept["id"]: "unsent"}


def test_a_late_save_for_a_chat_that_is_gone_or_not_yours_keeps_no_draft(fresh_db):
    uid, other = quick_user(), quick_user("other@core.test")
    gone, foreign = chats.create_thread(uid, model="offline"), chats.create_thread(other, model="offline")
    assert chats.delete_thread(uid, gone["id"])
    for key in (gone["id"], foreign["id"], "", "stash:a"):
        chat_drafts.set_draft(uid, key, "last keystroke")
    assert chat_drafts.list_drafts(uid) == {"": "last keystroke", "stash:a": "last keystroke"}


def test_drafts_share_one_size_budget_that_trimming_never_hits(fresh_db, monkeypatch):
    monkeypatch.setattr(chat_drafts, "DRAFTS_TOTAL_MAX", 10)
    uid = quick_user()
    chat_drafts.set_draft(uid, "stash:a", "12345")
    chat_drafts.set_draft(uid, "stash:b", "1234")
    with pytest.raises(ChatValidationError, match="too large") as over:
        chat_drafts.set_draft(uid, "stash:c", "12")
    assert over.value.status_code == 413
    with pytest.raises(ChatValidationError, match="too large"):
        chat_drafts.set_draft(uid, "stash:b", "123456")
    chat_drafts.set_draft(uid, "stash:b", "123456"[:5])
    # Over a lowered budget, a save that does not grow its draft still lands.
    monkeypatch.setattr(chat_drafts, "DRAFTS_TOTAL_MAX", 5)
    chat_drafts.set_draft(uid, "stash:a", "123")
    assert chat_drafts.list_drafts(uid) == {"stash:a": "123", "stash:b": "12345"}


@pytest.mark.parametrize("limit, error", [("DRAFTS_MAX", "too many"), ("DRAFTS_TOTAL_MAX", "too large")])
def test_parallel_saves_cannot_both_take_the_remaining_budget(fresh_db, monkeypatch, limit, error):
    uid = quick_user()
    monkeypatch.setattr(chat_drafts, limit, 1)
    with pytest.raises(ChatValidationError, match=error):
        _race(lambda: chat_drafts.set_draft(uid, "stash:a", "x"), (chat_tx, "event"),
              lambda: chat_drafts.set_draft(uid, "stash:b", "y"))
    assert chat_drafts.list_drafts(uid) == {"stash:a": "x"}


def test_size_budget_counts_characters_for_prior_saves_too(fresh_db, monkeypatch):
    uid = quick_user()
    monkeypatch.setattr(chat_drafts, "DRAFTS_TOTAL_MAX", 3)
    chat_drafts.set_draft(uid, "stash:a", "éé")
    chat_drafts.set_draft(uid, "stash:b", "x")
    with pytest.raises(ChatValidationError, match="too large"):
        chat_drafts.set_draft(uid, "stash:a", "abc")


def test_conditional_save_does_not_overwrite_a_concurrent_draft(fresh_db):
    uid = quick_user()
    with pytest.raises(ChatValidationError) as conflict:
        _race(lambda: chat_drafts.set_draft(uid, "", "mine", if_empty=True), (chat_tx, "event"),
              lambda: chat_drafts.set_draft(uid, "", "other", if_empty=True))
    assert conflict.value.status_code == 409
    assert chat_drafts.list_drafts(uid) == {"": "mine"}
