"""Wake bookkeeping read through the generated chat_runs.wake_pending column
(scripts/sql/2026-11-20-run-sweeps.sql): the sweep finds exactly the
finished background reports that still owe a wake, and batched row reads
keep the per-child results of the old one-row-at-a-time loops."""
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from app import chat_runs, chat_store, chats, db
from tests.core.agents._support import agent_of, child, coding_user, parent_and_thread


def _finished_background_child(uid):
    thread, parent = parent_and_thread(uid)
    bg = child(uid, thread, parent, background=True)
    chat_store.finish_run(bg["id"], {"content": "report"}, "completed")
    chat_store.finish_run(parent["id"], {"content": "ok"}, "completed")
    return parent["thread_id"], bg


def _swept():
    with patch.object(chat_runs, "schedule_wake") as woken:
        chat_runs.sweep_wakes()
    return [call.args for call in woken.call_args_list]


def _events(uid, kind):
    return db.fetchall("SELECT payload FROM chat_events WHERE user_id=? AND type=?", (uid, kind))


def test_the_sweep_wakes_a_finished_background_report_until_it_is_delivered(fresh_db):
    uid = coding_user()
    pk, bg = _finished_background_child(uid)

    assert _swept() == [(uid, pk)]
    assert [item["id"] for item in chat_store.wake_candidates(uid, pk)] == [bg["id"]]

    chat_store.mark_wake_sent([bg["id"]])
    assert _swept() == []
    assert chat_store.wake_candidates(uid, pk) == []


@pytest.mark.parametrize("stop_first", [True, False])
@pytest.mark.parametrize("resume", ["continue", "message"])
def test_same_second_stop_and_child_resume_obey_click_order_at_wake_and_admission(fresh_db, stop_first, resume):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    pk = parent["thread_id"]
    bg = child(uid, thread, parent, background=True)
    chat_store.save_turn_progress(bg["id"], [{"role": "user", "content": "inspect"}])
    chat_store.finish_run(bg["id"], {"content": "partial"}, "interrupted")
    chat_store.finish_run(parent["id"], {"content": "ok"}, "completed")

    now = datetime.now(timezone.utc)
    with patch.object(db, "now", return_value=now.strftime("%Y-%m-%dT%H:%M:%SZ")), patch("app.chat_run_state.datetime") as clock:
        clock.now.return_value = now
        if stop_first:
            assert chat_store.request_cancel(uid, parent["id"])
        if resume == "continue":
            chat_store.resume_run(uid, bg["id"])
        else:
            assert chat_store.message_child(uid, bg["id"], "again") == "continued"
        if not stop_first:
            assert chat_store.request_cancel(uid, parent["id"])

    chat_store.finish_run(bg["id"], {"content": "report"}, "completed")
    assert _swept() == ([(uid, pk)] if stop_first else [])
    assert chat_store.list_thread_agents(uid, pk)[0]["wake_state"] == ("retrying" if stop_first else "held")
    [candidate] = chat_store.wake_candidates(uid, pk)

    def admit():
        return chat_store.start_turn(uid, pk, "report", None, None, auto=True, auto_resumed_at=candidate["user_resumed_at"])

    if stop_first:
        assert admit()["run"]
    else:
        with pytest.raises(chats.ChatValidationError, match="explicit resume required"):
            admit()


def test_an_ambiguous_legacy_resume_does_not_override_stop():
    stamp = "2026-01-01T00:00:00Z"
    later = "2026-01-01T00:00:00.123456Z"
    assert not chat_store.resumed_after_stop({"user_resumed_at": stamp}, stamp)
    assert not chat_store.resumed_after_stop({"user_resumed_at": stamp}, later)
    assert chat_store.resumed_after_stop({"user_resumed_at": later}, stamp)


def test_the_wake_offers_task_id_only_for_a_child_with_a_saved_transcript(fresh_db):
    from tests.core.helpers import run_async

    uid = coding_user()
    texts = []

    def start_turn(user_id, thread_id, text, *args, **kwargs):
        texts.append(text)
        return {"run": None}

    for saved in (False, True):
        thread, parent = parent_and_thread(uid)
        bg = child(uid, thread, parent, background=True)
        if saved:
            chat_store.save_turn_progress(bg["id"], [{"role": "user", "content": "inspect"}, {"role": "assistant", "content": "report"}])
        chat_store.finish_run(bg["id"], {"content": "report"}, "completed")
        chat_store.finish_run(parent["id"], {"content": "ok"}, "completed")
        with patch.object(chat_store, "start_turn", side_effect=start_turn):
            run_async(chat_runs._wake_parent(uid, parent["thread_id"]))

    hint = "continue a child from its saved transcript"
    assert [hint in text for text in texts] == [False, True]


def test_a_fork_never_wakes_to_redeliver_a_report_its_source_owes(fresh_db):
    from app import chats

    uid = coding_user()
    pk, bg = _finished_background_child(uid)
    fork = chats.fork_thread(uid, pk)
    fork_pk = db.fetchone("SELECT id FROM chat_threads WHERE public_id=?", (fork["id"],))["id"]

    assert _swept() == [(uid, pk)]
    assert chat_store.wake_candidates(uid, fork_pk) == []


def test_a_report_the_user_stopped_is_never_swept_but_still_waits_as_a_candidate(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    bg = child(uid, thread, parent, background=True)
    chat_store.request_cancel_self(uid, bg["id"], by_user=True)
    chat_store.finish_run(bg["id"], {"content": "partial"}, "cancelled")
    chat_store.finish_run(parent["id"], {"content": "ok"}, "completed")

    assert _swept() == []
    candidates = chat_store.wake_candidates(uid, parent["thread_id"])
    assert [(item["id"], item["user_stopped"]) for item in candidates] == [(bg["id"], True)]


def test_a_repeated_child_id_is_counted_as_one_row_read_per_occurrence(fresh_db):
    uid = coding_user()
    _, bg = _finished_background_child(uid)

    chat_store.bump_wake_attempts([bg["id"], bg["id"]])
    assert agent_of(uid, bg["id"])["wake_attempts"] == 2

    chat_store.mark_wake_sent([bg["id"], bg["id"]])
    assert agent_of(uid, bg["id"])["wake_sent"] is True
    assert len(_events(uid, "agent.delivered")) == 1


def test_stop_all_flags_each_live_subagent_once(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    first = child(uid, thread, parent, background=True)
    second = child(uid, thread, parent, background=True, prompt="other")

    stopped = chat_store.request_cancel_thread_agents(uid, parent["id"])
    again = chat_store.request_cancel_thread_agents(uid, parent["id"])

    assert sorted(stopped) == sorted(again) == sorted([first["id"], second["id"]])
    flags = db.fetchall("SELECT cancel_requested FROM chat_runs WHERE id IN (?,?)", (first["id"], second["id"]))
    assert [row["cancel_requested"] for row in flags] == [chat_store.USER_STOPPED] * 2
    assert len(_events(uid, "agent.cancel_requested")) == 2
