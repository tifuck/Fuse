"""Retention must advance past ineligible pages without weakening safety checks."""
import pytest

from app import chats, db, retention
from tests.core.helpers import quick_user

from ._support import pk
from .test_media_retention import _age, _images, _iso, _kept, _set, _turn
from .test_retention import NOW, _chat, _state


@pytest.fixture(autouse=True)
def fresh_pages(monkeypatch):
    monkeypatch.setattr(retention, "_after", {})
    monkeypatch.setattr(retention, "_partial_media", None)


def test_sweep_pages_past_users_without_policy_and_wraps(fresh_db, monkeypatch):
    monkeypatch.setattr(retention, "_USER_PAGE", 1)
    first, second = quick_user(), quick_user("second@core.test")
    for uid in (first, second):
        _chat(uid, "old", idle_days=3)
    retention.set_settings(second, {"archive_hours": 24})
    assert retention.sweep(now=NOW)["archived_chats"] == 0
    retention.set_settings(first, {"archive_hours": 24})
    assert retention.sweep(now=NOW)["archived_chats"] == 1
    assert _state(second) == {"old": "archived"} and _state(first) == {"old": "open"}
    assert retention.sweep(now=NOW)["archived_chats"] == 1


def test_an_owner_exhausting_the_budget_yields_next_sweep(fresh_db, monkeypatch):
    monkeypatch.setattr(retention, "_SWEEP_MAX", 1)
    first, second = quick_user(), quick_user("second@core.test")
    for uid in (first, second):
        retention.set_settings(uid, {"archive_hours": 24})
        _chat(uid, "old", idle_days=3)
    _chat(first, "also old", idle_days=4)
    for _ in range(2):
        assert retention.sweep(now=NOW)["archived_chats"] == 1
    assert _state(second) == {"old": "archived"}
    assert sorted(_state(first).values()) == ["archived", "open"]
    assert retention.sweep(now=NOW)["archived_chats"] == 1


def test_age_and_orphan_cleanup_have_independent_bounds(fresh_db, monkeypatch):
    monkeypatch.setattr(retention, "_HISTORY_MAX", 1)
    monkeypatch.setattr(retention, "_SCAN_PAGE", 1)
    uid, gone = quick_user(), quick_user("gone@core.test")
    db.execute("DELETE FROM users WHERE id=?", (gone,))
    for name, owner, finished in (("a", uid, None), ("b", gone, None), ("c", uid, _iso(40)), ("d", uid, _iso(40))):
        db.execute("""INSERT INTO command_jobs (id,user_id,host_id,command,timeout_ms,status,created_at,finished_at)
                      VALUES (?,?,1,'example',1000,'completed',?,?)""", (name, owner, db.now(), finished))
    first = retention.prune_history()
    assert (first["jobs"], first["orphan_jobs"]) == (1, 0)
    second = retention.prune_history()
    assert (second["jobs"], second["orphan_jobs"]) == (1, 1)
    assert [r["id"] for r in db.fetchall("SELECT id FROM command_jobs")] == ["a"]


def test_transcript_page_advances_even_when_first_run_is_kept(fresh_db, monkeypatch):
    monkeypatch.setattr(retention, "_SCAN_PAGE", 1)
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline")
    newer, older = sorted((_turn(uid, thread, seed=n)["id"] for n in (1, 2)))
    _set(newer, days=3, created=3)
    _set(older, days=4, created=4)
    assert retention.prune_transcripts()["replaced_runs"] == 0
    assert _kept(older)
    assert retention.prune_transcripts()["replaced_runs"] == 1
    assert not _kept(older) and _kept(newer)


def test_busy_thread_yields_and_partial_media_waits_for_its_last_run(fresh_db, monkeypatch):
    monkeypatch.setattr(retention, "_SCAN_PAGE", 1)
    monkeypatch.setattr(retention, "_MEDIA_RUN_PAGE", 1)
    uid = quick_user()
    busy, due = (chats.create_thread(uid, model="offline") for _ in range(2))
    _turn(uid, busy)
    for n in (1, 2):
        _turn(uid, due, seed=n)
    for thread in (busy, due):
        _age(uid, thread, 10)
    db.execute("""INSERT INTO command_jobs (id,user_id,host_id,thread_id,command,timeout_ms,status,created_at)
                  VALUES ('busy',?,1,?,'example',1000,'running',?)""", (uid, pk(uid, busy["id"]), db.now()))
    assert retention.purge_idle_media() == {"threads": 0, "images": 0}
    assert _images(uid, busy) and _images(uid, due)
    assert retention.purge_idle_media() == {"threads": 0, "images": 2}
    assert not db.fetchone("SELECT 1 FROM chat_media_purges")
    assert retention.purge_idle_media() == {"threads": 1, "images": 0}
    assert db.fetchone("SELECT thread_id FROM chat_media_purges")["thread_id"] == pk(uid, due["id"])
    assert _images(uid, busy)
