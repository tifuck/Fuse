"""Cold and warm searches across the full visible transcript history."""
import json

import pytest

from app import chat_thread_search, chat_threads, chats, db
from scripts import check_schema
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import quick_user


@pytest.fixture
def search_db(fresh_db):
    # The sandbox's source schema may predate the additive search table.
    with db.tx() as conn:
        if not conn.native("SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE()"
                           " AND table_name='chat_thread_search'").fetchone():
            expected = check_schema.expected_schema(check_schema.SCHEMA_SQL.read_text(encoding="utf-8"))
            conn.native(expected["chat_thread_search"]["create"])
    return quick_user()


def test_old_hits_survive_thread_and_byte_boundaries_without_reloading_transcripts(search_db, monkeypatch):
    uid = search_db
    stamp = db.now()
    with db.tx() as conn:
        conn.executemany(
            "INSERT INTO chat_threads(user_id,title,messages,created_at,updated_at) VALUES(?,?,?,?,?)",
            [(uid, str(n), json.dumps([{"role": "user", "content": "distant" if n == 0 else "other"}]), stamp, stamp)
             for n in range(502)],
        )
    monkeypatch.setattr(chat_thread_search, "_BATCH_BYTES", 1000)
    assert [r["title"] for r in chats.search_threads(uid, "istan")] == ["0"]
    assert db.fetchone("SELECT COUNT(*) AS n FROM chat_thread_search")["n"] == 502
    reads = []
    fetchall = db.fetchall

    def observe(sql, args=()):
        assert "t.messages" not in sql
        rows = fetchall(sql, args)
        if " AS body" in sql:
            reads.extend(rows)
        return rows

    monkeypatch.setattr(db, "fetchall", observe)
    assert [r["snippet"] for r in chats.search_threads(uid, "distan")] == ["distant"]
    assert [r["body"] for r in reads] == ["distant"]


def test_search_refreshes_edits_and_rechecks_index_candidates(search_db):
    uid = search_db
    thread = chats.create_thread(uid, model="offline", title="Notes", messages=[{"role": "user", "content": "abc def cde"}])
    assert chats.search_threads(uid, "def")
    assert chats.search_threads(uid, "abcdef") == []
    chats.update_thread(uid, thread["id"], messages=[{"role": "user", "content": "ПРИВЕТ 👋 100%_ok"}],
                        archived=True, expected_revision=thread["revision"])
    assert chat_threads.search_thread_lists(uid, "def") == ([], [])
    with web_client() as web:
        sign_in(web, uid)
        for q in ("рив 👋 %_", "OK", "0", "0%_ok Notes"):
            result = web.get("/chat/threads", params={"q": q}).json()
            assert result["threads"] == []
            assert [r["snippet"] for r in result["archived"]] == ["ПРИВЕТ 👋 100%_ok"]


def test_legacy_assistant_thread_is_listed_opened_and_archived_as_a_chat(search_db):
    uid = search_db
    thread = chats.create_thread(uid, messages=[{"role": "user", "content": "legacy notes"}])
    public = thread["id"]
    db.execute("UPDATE chat_threads SET kind='assistant' WHERE public_id=?", (public,))
    with web_client() as web:
        sign_in(web, uid)
        for url in ("/chat/sync", "/chat/threads"):
            [row] = web.get(url).json()["threads"]
            assert (row["id"], row["kind"]) == (public, "chat")
        opened = web.get(f"/chat/threads/{public}").json()
        assert opened["kind"] == "chat" and opened["messages"] == thread["messages"]
    [hit] = chats.search_threads(uid, "legacy")
    assert hit["id"] == public and hit["kind"] == "chat"
    chats.update_thread(uid, public, messages=[{"role": "user", "content": "edited legacy notes"}],
                        expected_revision=thread["revision"], archived=True)
    assert chat_threads.archived_counts(uid) == {"chat": 1, "project": 0}
    assert chats.list_threads(uid) == []
    open_hits, archived = chat_threads.search_thread_lists(uid, "legacy")
    assert open_hits == [] and [row["id"] for row in archived] == [public]


def test_only_the_owners_visible_prose_is_indexed(search_db):
    uid = search_db
    messages = [{"role": "user", "content": "automatic", "auto": True},
                {"role": "tool", "content": "internal"},
                {"role": "assistant", "tools": [{"output": "hidden"}], "content": "**shown**"}]
    stamp = db.now()
    other = quick_user("other@core.test")
    with db.tx() as conn:
        for owner, kind in ((uid, "chat"), (other, "chat"), (uid, "assistant")):
            conn.execute("INSERT INTO chat_threads(user_id,kind,messages,created_at,updated_at) VALUES(?,?,?,?,?)",
                         (owner, kind, json.dumps(messages), stamp, stamp))
    hits = chats.search_threads(uid, "shown")
    assert [(r["kind"], r["snippet"]) for r in hits] == [("chat", "shown"), ("chat", "shown")]
    assert [r["body"] for r in db.fetchall("SELECT body FROM chat_thread_search")] == ["shown", "shown"]
    for hidden in ("internal", "automatic", "hidden"):
        assert chats.search_threads(uid, hidden) == []


def test_an_edit_racing_a_refresh_cannot_publish_a_stale_hit(search_db, monkeypatch):
    uid = search_db
    thread = chats.create_thread(uid, model="offline", title="Notes", messages=[{"role": "user", "content": "outdated"}])
    project = chat_thread_search._project

    def race(raw):
        chats.update_thread(uid, thread["id"], messages=[{"role": "user", "content": "current"}],
                            expected_revision=thread["revision"])
        return project(raw)

    with monkeypatch.context() as patch:
        patch.setattr(chat_thread_search, "_project", race)
        assert chats.search_threads(uid, "outdated") == []
    assert not db.fetchone("SELECT 1 FROM chat_thread_search")
    assert chats.search_threads(uid, "current")[0]["snippet"] == "current"


def test_oversized_vocabulary_falls_back_to_exact_projection_search(search_db, monkeypatch):
    monkeypatch.setattr(chat_thread_search, "_MAX_GRAMS", 3)
    chats.create_thread(search_db, model="offline", title="Notes", messages=[{"role": "user", "content": "the quick fox"}])
    assert chats.search_threads(search_db, "absent") == []
    assert [r["title"] for r in chats.search_threads(search_db, "ui fox")] == ["Notes"]
