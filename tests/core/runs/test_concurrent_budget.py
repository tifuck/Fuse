"""Live capacity includes admissions that have not committed yet."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from app import chat_children, chat_history, chat_recovery, chat_store, chats, db
from tests.core.agents._support import child, parent_and_thread, set_running
from tests.core.helpers import quick_user


def _start(uid, thread):
    return chat_store.start_turn(uid, thread["id"], "hello", thread["revision"], "go-" + str(thread["id"]))


def _pause_first_build(monkeypatch):
    entered, release = Event(), Event()
    build = chat_history.build

    def pause(*args, **kwargs):
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        return build(*args, **kwargs)

    monkeypatch.setattr(chat_history, "build", pause)
    return entered, release


def test_unrelated_turn_commits_during_history_replay_and_retry_keeps_receipt_at_capacity(fresh_db, monkeypatch):
    uid = quick_user()
    first, second = [chats.create_thread(uid, model="offline") for _ in range(2)]
    monkeypatch.setattr(chat_children, "LIVE_PROCESS_RUNS", 2)
    entered, release = _pause_first_build(monkeypatch)
    with ThreadPoolExecutor(2) as pool:
        slow = pool.submit(_start, uid, first)
        try:
            assert entered.wait(5)
            fast = pool.submit(_start, uid, second).result(5)
            assert fast["run"]["status"] == "queued"
            assert _start(uid, second)["idempotent"]
        finally:
            release.set()
        assert slow.result()["run"]["status"] == "queued"


def test_pending_root_counts_against_children_and_resumes_and_releases_on_rollback(fresh_db, monkeypatch):
    uid, other = quick_user(), quick_user("other@core.test")
    thread, parent = parent_and_thread(uid)
    _, stopped = parent_and_thread(other)
    set_running(stopped["id"])
    chat_store.save_turn_progress(stopped["id"], [{"role": "user", "content": "Hello"}])
    chat_store.finish_run(stopped["id"], {"content": "stopped"}, "cancelled")
    pending = chats.create_thread(other, model="offline")
    monkeypatch.setattr(chat_children, "LIVE_PROCESS_RUNS", 2)
    entered, release = _pause_first_build(monkeypatch)

    def fail(*args):
        raise ValueError("failed history replay")

    monkeypatch.setattr(chat_history, "input_hashes", fail)
    with ThreadPoolExecutor(1) as pool:
        turn = pool.submit(_start, other, pending)
        try:
            assert entered.wait(5)
            with pytest.raises(chat_children.SpawnCapError, match="capacity"):
                child(uid, thread, parent)
            with pytest.raises(chats.ChatValidationError, match="capacity") as full:
                chat_store.resume_run(other, stopped["id"])
            assert full.value.status_code == 429
        finally:
            release.set()
        with pytest.raises(ValueError, match="failed history replay"):
            turn.result()
    assert child(uid, thread, parent)["status"] == "queued"
    assert db.fetchone("SELECT COUNT(*) FROM chat_runs WHERE status IN ('running','queued')")[0] == 2


@pytest.mark.parametrize("budget", ["LIVE_PROCESS_RUNS", "LIVE_USER_RUNS"])
def test_children_count_against_new_root_capacity(fresh_db, monkeypatch, budget):
    uid = quick_user()
    child(uid, *parent_and_thread(uid))
    monkeypatch.setattr(chat_children, budget, 2)
    with pytest.raises(chats.ChatValidationError) as full:
        _start(uid, chats.create_thread(uid, model="offline"))
    assert full.value.status_code == 429


def test_boot_does_not_requeue_more_than_the_remaining_worker_capacity(fresh_db, monkeypatch):
    uid = quick_user()
    _, crashed = parent_and_thread(uid)
    set_running(crashed["id"])
    chat_store.save_turn_progress(crashed["id"], [{"role": "user", "content": "Hello"}])
    _, queued = parent_and_thread(uid)
    monkeypatch.setattr(chat_children, "LIVE_PROCESS_RUNS", 1)
    chat_recovery.recover_runs()
    assert chat_store.get_run(uid, crashed["id"])["status"] == "running"
    assert chat_store.get_run(uid, queued["id"])["status"] == "queued"
