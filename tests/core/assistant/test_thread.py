"""Former personal chats are ordinary chats without surprise expiry of legacy history."""
from datetime import datetime, timedelta, timezone

import pytest

from app import chat_threads, chats, db, retention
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


def _legacy(uid):
    public = chats.create_thread(uid, model="offline", title="hello assistant")["id"]
    pk = chats.resolve_thread_pk(uid, public)
    db.execute("UPDATE chat_threads SET kind='assistant' WHERE id=?", (pk,))
    return pk


def test_cannot_create_an_assistant_thread(adb, web):
    uid = quick_user()
    with pytest.raises(chats.ChatValidationError):
        chats.create_thread(uid, kind="assistant")
    sign_in(web, uid)
    res = web.post("/chat/threads", json={"kind": "assistant", "command_id": "c1"})
    assert res.status_code == 422
    assert db.fetchone("SELECT COUNT(*) AS n FROM chat_threads WHERE user_id=?", (uid,))["n"] == 0


def test_legacy_chat_is_in_lists_search_counts_and_sync(adb, web):
    uid = quick_user()
    chats.create_thread(uid, model="offline", title="hello plain")
    tid = _legacy(uid)
    public = chats.public_id_for(tid)

    assert sorted(t["title"] for t in chats.list_threads(uid, archived=None)) == ["hello assistant", "hello plain"]
    assert sorted(t["title"] for t in chats.search_threads(uid, "hello")) == ["hello assistant", "hello plain"]
    db.execute("UPDATE chat_threads SET archived=1 WHERE user_id=?", (uid,))
    assert chat_threads.archived_counts(uid) == {"chat": 2, "project": 0}
    assert sorted(t["title"] for t in chats.list_threads(uid, archived=True)) == ["hello assistant", "hello plain"]
    db.execute("UPDATE chat_threads SET archived=0 WHERE user_id=?", (uid,))

    sign_in(web, uid)
    sync = web.get("/chat/sync").json()
    assert sorted(t["title"] for t in sync["threads"]) == ["hello assistant", "hello plain"]
    lists = web.get("/chat/threads").json()
    assert sorted(t["title"] for t in lists["threads"] + lists["archived"]) == ["hello assistant", "hello plain"]
    opened = web.get(f"/chat/threads/{public}")
    assert opened.status_code == 200 and opened.json()["kind"] == "chat"


def test_former_assistant_chat_can_be_archived_forked_and_moved(adb):
    uid = quick_user()
    tid = _legacy(uid)
    chats.update_thread(uid, tid, archived=True)
    assert db.fetchone("SELECT archived FROM chat_threads WHERE id=?", (tid,))["archived"]
    chats.update_thread(uid, tid, archived=False)
    assert chats.fork_thread(uid, tid)["kind"] == "chat"
    host = make_host(uid)
    chats.move_thread_to_project(uid, tid, host, make_project(uid, host))
    assert db.fetchone("SELECT kind FROM chat_threads WHERE id=?", (tid,))["kind"] == "project"


def test_retention_never_archives_deletes_or_purges_it(adb, monkeypatch):
    uid = quick_user()
    plain = chats.resolve_thread_pk(uid, chats.create_thread(uid, model="offline", title="plain")["id"])
    tid = _legacy(uid)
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
