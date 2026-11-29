"""The assistant's thread: one per user, made on first use, reachable by its
id through the thread routes, and left out of every list, search, archive
count and retention pass."""
from datetime import datetime, timedelta, timezone

import pytest

from app import assistant, chat_threads, chats, db, retention
from app.config import settings
from tests.core.auth._support import sign_in
from tests.core.features._support import make_host, make_project
from tests.core.helpers import quick_user

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def _iso(days_ago: float) -> str:
    return (NOW - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _age(tid, days):
    db.execute("UPDATE chat_threads SET created_at=?, updated_at=?, active_at=? WHERE id=?",
               (_iso(days), _iso(days), _iso(days), tid))


def test_one_thread_per_user_made_on_first_use(adb):
    uid = quick_user()
    tid = assistant.ensure_thread(uid)
    assert assistant.ensure_thread(uid) == tid
    row = db.fetchone("SELECT kind, title, title_state FROM chat_threads WHERE id=?", (tid,))
    assert (row["kind"], row["title"], row["title_state"]) == ("assistant", assistant.profile(uid)["name"], "user")
    chats.delete_thread(uid, tid)
    again = assistant.ensure_thread(uid)
    assert again != tid and db.fetchone("SELECT kind FROM chat_threads WHERE id=?", (again,))["kind"] == "assistant"


def test_a_concurrent_first_use_keeps_one_thread(adb, monkeypatch):
    uid = quick_user()
    assistant.profile(uid)
    real = chat_threads.create_thread

    def racing(*args, **kwargs):
        theirs = real(*args, **kwargs)
        db.execute("UPDATE assistant_profiles SET thread_id=? WHERE user_id=?",
                   (chats.resolve_thread_pk(uid, theirs["id"]), uid))
        return real(*args, **kwargs)

    monkeypatch.setattr(chat_threads, "create_thread", racing)
    tid = assistant.ensure_thread(uid)
    rows = db.fetchall("SELECT id FROM chat_threads WHERE user_id=? AND kind='assistant'", (uid,))
    assert [row["id"] for row in rows] == [tid]


def test_only_internal_callers_make_an_assistant_thread(adb, web):
    uid = quick_user()
    with pytest.raises(chats.ChatValidationError):
        chats.create_thread(uid, kind="assistant")
    sign_in(web, uid)
    res = web.post("/chat/threads", json={"kind": "assistant", "command_id": "c1"})
    assert res.status_code == 422
    assert db.fetchone("SELECT COUNT(*) AS n FROM chat_threads WHERE user_id=?", (uid,))["n"] == 0


def test_hidden_from_lists_search_counts_and_sync(adb, web):
    uid = quick_user()
    chats.create_thread(uid, model="offline", title="hello plain")
    tid = assistant.ensure_thread(uid)
    db.execute("UPDATE chat_threads SET title='hello assistant' WHERE id=?", (tid,))
    public = chats.public_id_for(tid)

    assert [t["title"] for t in chats.list_threads(uid, archived=None)] == ["hello plain"]
    assert [t["title"] for t in chats.search_threads(uid, "hello")] == ["hello plain"]
    db.execute("UPDATE chat_threads SET archived=1 WHERE user_id=?", (uid,))
    assert chat_threads.archived_counts(uid) == {"chat": 1, "project": 0}
    assert [t["title"] for t in chats.list_threads(uid, archived=True)] == ["hello plain"]
    db.execute("UPDATE chat_threads SET archived=0 WHERE user_id=?", (uid,))

    sign_in(web, uid)
    sync = web.get("/chat/sync").json()
    assert [t["title"] for t in sync["threads"]] == ["hello plain"]
    lists = web.get("/chat/threads").json()
    assert [t["title"] for t in lists["threads"] + lists["archived"]] == ["hello plain"]
    opened = web.get(f"/chat/threads/{public}")
    assert opened.status_code == 200 and opened.json()["kind"] == "assistant"


def test_cannot_be_archived_moved_or_forked_into_another_assistant(adb):
    uid = quick_user()
    tid = assistant.ensure_thread(uid)
    with pytest.raises(chats.ChatValidationError) as err:
        chats.update_thread(uid, tid, archived=True)
    assert err.value.status_code == 409
    host = make_host(uid)
    with pytest.raises(chats.ChatValidationError):
        chats.move_thread_to_project(uid, tid, host, make_project(uid, host))
    fork = chats.fork_thread(uid, tid)
    assert fork["kind"] == "chat"
    assert db.fetchone("SELECT kind, archived, project_id FROM chat_threads WHERE id=?", (tid,))["kind"] == "assistant"


def test_retention_never_archives_deletes_or_purges_it(adb, monkeypatch):
    uid = quick_user()
    plain = chats.resolve_thread_pk(uid, chats.create_thread(uid, model="offline", title="plain")["id"])
    tid = assistant.ensure_thread(uid)
    _age(plain, 400)
    _age(tid, 400)
    prefs = {"archive_hours": 24, "archive_chats": True, "archive_projects": True, "delete_days": 1,
             "limits": {"archive_days": 0, "delete_days": 0, "idle_days": 0}}
    retention.sweep_user(uid, prefs, now=NOW)
    assert db.fetchone("SELECT archived FROM chat_threads WHERE id=?", (plain,))["archived"] == 1
    monkeypatch.setattr(settings, "chat_media_idle_days", 30)
    retention.purge_idle_media()
    purged = {row["thread_id"] for row in db.fetchall("SELECT thread_id FROM chat_media_purges")}
    assert purged == {plain}
    prefs["limits"]["idle_days"] = 30
    retention.sweep_user(uid, prefs, now=NOW)
    assert db.fetchone("SELECT 1 FROM chat_threads WHERE id=?", (plain,)) is None
    assert db.fetchone("SELECT archived FROM chat_threads WHERE id=?", (tid,))["archived"] == 0
