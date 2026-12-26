"""Cheaper read paths that must answer exactly as before: thread writes that
publish after building their view, search snippets read from a transcript
head, the list's running flags, chunked event pruning with cached replay
floors, the batched title sweep, legacy history recovery, the split thread
snapshot, the unchanged answer to a kept copy, brief saves and the project
instructions file without its body."""
import json
from unittest.mock import patch
from uuid import uuid4

from app import chat_events, chat_store, chat_threads, chat_titles, chat_tx, chats, db
from app.web import chat as chat_web
from tests.core.helpers import make_user, quick_user

from ._support import events, pk
from .test_history import RESULT, _next_turn, _tool_rows, _tool_turn


def _publish(uid, kind="test.ping"):
    with chat_tx.transaction() as conn:
        return chat_tx.event(conn, uid, kind, None, {})


def test_a_thread_write_answers_with_the_cursor_of_its_own_event(fresh_db):
    uid = quick_user()
    created = chats.create_thread(uid, model="offline", title="First")
    assert created["event_cursor"] == chat_store.cursor(uid)

    saved = chats.update_thread(uid, created["id"], messages=[{"role": "user", "content": "hello"}],
                                expected_revision=created["revision"])
    forked = chats.fork_thread(uid, created["id"])

    last = events(uid)[-2:]
    assert [(e["type"], e["thread_id"]) for e in last] == [("thread.updated", saved["id"]), ("thread.updated", forked["id"])]
    assert saved["event_cursor"] == last[0]["id"] and saved["thread_cursor"] <= saved["event_cursor"]
    assert forked["event_cursor"] == last[1]["id"] == chat_store.cursor(uid)


def test_a_snippet_past_the_transcript_head_reads_the_whole_transcript(fresh_db):
    uid = quick_user()
    filler = [{"role": "user", "content": "filler words " * 3000}] * 3
    late = chats.create_thread(uid, model="offline", title="Late",
                               messages=[*filler, {"role": "user", "content": "the late needle is here"}])
    early = chats.create_thread(uid, model="offline", title="Early",
                                messages=[{"role": "user", "content": "an early needle first"}, *filler])
    stored = {row["id"]: row["messages"] for row in db.fetchall("SELECT id, messages FROM chat_threads WHERE user_id=?", (uid,))}
    assert all(len(raw) > chat_threads._SNIPPET_HEAD for raw in stored.values())

    hits = {t["title"]: t["snippet"] for t in chats.search_threads(uid, "needle")}

    assert hits == {"Late": chat_threads._snippet(stored[pk(uid, late["id"])], "needle"),
                    "Early": chat_threads._snippet(stored[pk(uid, early["id"])], "needle")}
    assert hits == {"Late": "the late needle is here", "Early": "an early needle first"}


def test_search_answers_both_lists_across_bounded_byte_windows(fresh_db):
    from app import chat_thread_search

    uid = quick_user()
    text = [{"role": "user", "content": "a needle in here " + "x" * 300}]
    chats.create_thread(uid, model="offline", title="Titled needle")
    chats.create_thread(uid, model="offline", title="Old", messages=text)
    chats.create_thread(uid, model="offline", title="New", messages=text)
    shelved = chats.create_thread(uid, model="offline", title="Shelved", messages=text)
    chats.update_thread(uid, shelved["id"], archived=True)

    def titles(lists):
        return [[t["title"] for t in hits] for hits in lists]

    assert titles(chat_threads.search_thread_lists(uid, "needle")) == [["Titled needle", "New", "Old"], ["Shelved"]]
    assert [t["title"] for t in chats.search_threads(uid, "needle", archived=True)] == ["Shelved"]
    # The byte budget limits each read, never the set of searchable chats.
    with patch.object(chat_thread_search, "_BATCH_BYTES", 100), patch.object(
            chat_thread_search, "_bodies", wraps=chat_thread_search._bodies) as reads:
        assert titles(chat_threads.search_thread_lists(uid, "needle")) == [["Titled needle", "New", "Old"], ["Shelved"]]
        assert reads.call_count == 4
        assert all(len(call.args[1]) == 1 for call in reads.call_args_list)


def test_search_pages_past_automatic_only_hits_before_limiting_each_list(fresh_db):
    uid = quick_user()
    visible = json.dumps([{"role": "user", "content": "visible needle"}])
    hidden = json.dumps([{"role": "user", "content": "needle", "auto": True}])
    stamp = db.now()
    with db.tx() as conn:
        for archived in (0, 1):
            for n in range(101):
                conn.execute("INSERT INTO chat_threads(user_id,title,archived,messages,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                             (uid, f"Chat {n}", archived, hidden if n >= 51 else visible, stamp, stamp))

    for archived, hits in enumerate(chat_threads.search_thread_lists(uid, "needle")):
        assert [t["title"] for t in hits] == [f"Chat {n}" for n in range(50, 0, -1)]
        assert all(t["archived"] == archived and t["snippet"] == "visible needle" for t in hits)


def test_the_list_marks_a_chat_with_a_live_background_job_running(fresh_db):
    uid = quick_user()
    busy = chats.create_thread(uid, model="offline", title="Job")
    chats.create_thread(uid, model="offline", title="Idle")
    db.execute(
        "INSERT INTO command_jobs(id,user_id,host_id,thread_id,command,background,timeout_ms,status,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (uuid4().hex[:12], uid, 0, pk(uid, busy["id"]), "make", 1, 1000, "running", db.now()),
    )

    assert {t["title"]: t["running"] for t in chats.list_threads(uid)} == {"Job": True, "Idle": False}
    assert {t["title"]: t["running"] for t in chats.list_threads(uid, archived=None)} == {"Job": True, "Idle": False}


def test_the_sync_marks_a_chat_with_a_live_run_or_background_job_running(fresh_db):
    from unittest.mock import AsyncMock

    from tests.core.auth._support import sign_in, web_client

    uid = quick_user()
    running = chats.create_thread(uid, model="offline", title="Run")
    busy = chats.create_thread(uid, model="offline", title="Job")
    chats.create_thread(uid, model="offline", title="Idle")
    db.execute("INSERT INTO chat_runs(id,thread_id,user_id,status,request,message_id,message,created_at,updated_at)"
               " VALUES(?,?,?,'running','{}','m','{}',?,?)", (uuid4().hex, pk(uid, running["id"]), uid, db.now(), db.now()))
    db.execute(
        "INSERT INTO command_jobs(id,user_id,host_id,thread_id,command,background,timeout_ms,status,created_at) "
        "VALUES(?,?,?,?,?,?,?,?,?)",
        (uuid4().hex[:12], uid, 0, pk(uid, busy["id"]), "make", 1, 1000, "running", db.now()),
    )

    # The reap after the reply would take the run for an orphan.
    with web_client() as web, patch.object(chat_web, "_reap_and_resume", AsyncMock()):
        sign_in(web, uid)
        synced = web.get("/chat/sync").json()["threads"]
    assert {t["title"]: t["running"] for t in synced} == {"Run": True, "Job": True, "Idle": False}


def test_the_list_and_its_event_mark_a_chat_with_a_permission_card_waiting(fresh_db):
    from app import permissions
    from tests.core.auth._support import sign_in, web_client

    uid = quick_user()
    asking = chats.create_thread(uid, model="offline", title="Asking")
    chats.create_thread(uid, model="offline", title="Quiet")
    answered = chats.create_thread(uid, model="offline", title="Answered")

    def ask(thread, status):
        db.execute(
            "INSERT INTO chat_permission_asks(id,user_id,thread_id,run_id,status,kind,tool,path,cwd,command,secret,"
            "created_at,expires_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (uuid4().hex[:12], uid, pk(uid, thread["id"]), "r", status, "path", "read_file", "/etc/x", "", "", 0,
             db.now(), "2999-01-01T00:00:00Z"),
        )
    ask(asking, "pending")
    ask(answered, "allowed")

    assert {t["title"]: t["waiting"] for t in chats.list_threads(uid)} == {"Asking": True, "Quiet": False, "Answered": False}
    assert [t["title"] for t in chat_threads.search_thread_lists(uid, "Asking")[0] if t["waiting"]] == ["Asking"]
    with web_client() as web:
        sign_in(web, uid)
        synced = web.get("/chat/sync").json()["threads"]
    assert {t["title"]: t["waiting"] for t in synced} == {"Asking": True, "Quiet": False, "Answered": False}

    permissions._publish_waiting(uid, pk(uid, asking["id"]))
    db.execute("UPDATE chat_permission_asks SET status='allowed' WHERE thread_id=?", (pk(uid, asking["id"]),))
    permissions._publish_waiting(uid, pk(uid, asking["id"]))
    sent = [(e["thread_id"], e["payload"]["waiting"]) for e in events(uid) if e["type"] == "permission.waiting"]
    assert sent == [(asking["id"], True), (asking["id"], False)]


def test_pruning_in_chunks_moves_the_floor_past_a_cached_one(fresh_db):
    uid = make_user()
    old = [_publish(uid) for _ in range(5)]
    db.execute(f"UPDATE chat_events SET created_at='2020-01-01T00:00:00Z' WHERE id IN ({','.join('?' * len(old))})", old)
    fresh = _publish(uid)
    # Caches the floor (0) and the committed cursor.
    assert chat_events.replay_valid(uid, old[0]) is True
    assert chat_store.committed_floor(uid) == 0

    with patch.object(chat_tx, "PRUNE_CHUNK", 2):
        chat_store.prune_events()

    assert [e["id"] for e in events(uid)] == [fresh]
    assert chat_events.replay_valid(uid, old[3]) is False
    assert chat_events.replay_valid(uid, old[4]) is True
    assert chat_events.replay_valid(uid, fresh) is True
    assert chat_events.replay_valid(uid, fresh + 1) is False


def test_a_floor_read_that_overlaps_a_prune_is_not_cached(fresh_db):
    uid = make_user()
    _publish(uid)
    epoch = chat_store.prune_epoch()
    real = chat_tx.transaction

    def overlapping(*args, **kwargs):
        # A socket read its floor before this prune started; it finishes after.
        chat_store.remember_floor(uid, 0, epoch)
        return real(*args, **kwargs)

    with patch.object(chat_tx, "transaction", new=overlapping):
        chat_store.prune_events()

    assert chat_store.committed_floor(uid) is None
    chat_store.remember_floor(uid, 0, epoch)
    assert chat_store.committed_floor(uid) is None


def test_the_title_sweep_marks_every_unqualified_chat_attempted(fresh_db):
    uid = make_user()
    ids = []
    for text in ("hi", "/compact now please"):
        thread = chats.create_thread(uid, model="offline")
        chat_store.start_turn(uid, thread["id"], text, thread["revision"], None)
        ids.append(pk(uid, thread["id"]))

    assert chat_titles.pending_title_threads() == []

    rows = db.fetchall(f"SELECT title_attempted_at FROM chat_threads WHERE id IN ({','.join('?' * len(ids))})", ids)
    assert len(rows) == 2 and all(row["title_attempted_at"] for row in rows)


def test_history_without_its_retained_cache_recovers_tool_rounds_from_the_runs(fresh_db):
    uid = make_user()
    thread = _tool_turn(uid)
    db.execute("UPDATE chat_threads SET retained_history='{}' WHERE id=?", (pk(uid, thread["id"]),))

    sent = _next_turn(uid, thread)

    assert [m["content"] for m in _tool_rows(sent)] == [RESULT]


def _long_thread(uid, turns=12):
    rows = [{"role": role, "content": f"{role} {n}"} for n in range(turns) for role in ("user", "assistant")]
    return chats.create_thread(uid, model="offline", messages=rows)


def test_a_split_snapshot_sends_its_tail_once_and_the_rest_joins_it(fresh_db):
    from tests.core.auth._support import sign_in, web_client

    uid = make_user()
    thread = _long_thread(uid)
    with web_client() as web:
        sign_in(web, uid)
        whole = web.get(f"/chat/threads/{thread['id']}?pack=1").json()
        head, rest = (json.loads(line) for line in web.get(f"/chat/threads/{thread['id']}?pack=1&stream=split").text.splitlines())
        _, older = (json.loads(line) for line in web.get(f"/chat/threads/{thread['id']}?pack=1&stream=1").text.splitlines())

    tail = chat_web.THREAD_TAIL
    assert len(whole["messages"]) == 24 > tail
    assert head["partial"] and head["message_count"] == 24 and head["messages"] == whole["messages"][-tail:]
    # The second line is only what the first lacks, from the same build.
    assert rest["rest"] and rest["messages"] == whole["messages"][:-tail]
    assert {k: rest[k] for k in ("id", "revision", "event_cursor", "thread_cursor")} == \
        {k: head[k] for k in ("id", "revision", "event_cursor", "thread_cursor")}
    assert rest["segments_packed"] is True and "run" not in rest
    # Pages from before ask ?stream=1 and still get the whole thread second.
    assert older == whole


def test_early_tail_precedes_a_cold_meter_and_rejoins_the_same_read(fresh_db):
    from tests.core.auth._support import sign_in, web_client
    from app import chat_history

    uid = make_user()
    thread = _long_thread(uid)
    url = f"/chat/threads/{thread['id']}?pack=1"
    with web_client() as web:
        sign_in(web, uid)
        whole = web.get(url).json()
        order = []
        build, line = chat_history.build, chat_web._json_line

        def measure(*args, **kwargs):
            order.append("meter")
            return build(*args, **kwargs)

        def send(data):
            order.append("tail" if data.get("partial") else "rest")
            return line(data)

        with patch.object(chat_threads, "_cached_meter", return_value=None), patch.object(chat_history, "build", measure), patch.object(chat_web, "_json_line", send):
            response = web.get(url + "&stream=split&early=1")
        assert order == ["tail", "meter", "rest"]
        head, rest = map(json.loads, response.text.splitlines())
        assert head["compaction"]["meter"] is None
        assert rest["meter"] == whole["compaction"]["meter"]
        assert rest["messages"] + head["messages"] == whole["messages"]
        assert all(head[key] == rest[key] for key in ("id", "revision", "thread_cursor", "event_cursor"))
        hit = web.get(url + f"&stream=split&early=1&observed_thread_cursor={head['thread_cursor']}")
        assert hit.json()["unchanged"] is True


def test_early_snapshot_batches_older_messages_without_changing_the_wire_format(fresh_db):
    from tests.core.auth._support import sign_in, web_client

    uid = make_user()
    thread = _long_thread(uid, turns=2 * chat_web.THREAD_TAIL + 1)
    url = f"/chat/threads/{thread['id']}?pack=1"
    with web_client() as web:
        sign_in(web, uid)
        whole = web.get(url).json()
        with patch.object(chats, "pack_segment_text", wraps=chats.pack_segment_text) as pack:
            head, rest = map(json.loads, web.get(url + "&stream=split&early=1").text.splitlines())
        first, *pages = map(json.loads, web.get(url + "&stream=split&early=1&pages=1").text.splitlines())
    assert len(pages) > 1
    assert [page["offset"] for page in pages] == list(range(0, len(rest["messages"]), chat_web.THREAD_TAIL))
    assert [m for page in pages for m in page["messages"]] + first["messages"] == whole["messages"]
    assert pages[-1]["meter"] == whole["compaction"]["meter"]
    assert rest["rest"] and rest["segments_packed"]
    assert rest["messages"] + head["messages"] == whole["messages"]
    assert all(len(call.args[0]) <= chat_web.THREAD_TAIL for call in pack.call_args_list)


def test_a_thread_unchanged_at_the_cursor_a_page_kept_answers_unchanged(fresh_db):
    from tests.core.auth._support import sign_in, web_client

    uid = make_user()
    thread = _long_thread(uid)
    with web_client() as web:
        sign_in(web, uid)
        head = json.loads(web.get(f"/chat/threads/{thread['id']}?pack=1&stream=split").text.splitlines()[0])
        kept = f"/chat/threads/{thread['id']}?pack=1&stream=split&observed_thread_cursor={head['thread_cursor']}"
        same = web.get(kept)
        chats.update_thread(uid, thread["id"], title="Renamed")
        moved = web.get(kept)

    assert same.headers["content-type"].startswith("application/json")
    assert same.json() == {"unchanged": True, "event_cursor": head["thread_cursor"], "thread_cursor": head["thread_cursor"], "compacting": False}
    assert "ndjson" in moved.headers["content-type"]
    assert json.loads(moved.text.splitlines()[0])["title"] == "Renamed"


def test_a_brief_transcript_save_answers_with_the_row_and_no_transcript(fresh_db):
    uid = quick_user()
    thread = chats.create_thread(uid, model="offline", messages=[{"role": "user", "content": "one"}])
    cursor = chat_store.cursor(uid)

    saved = chats.update_thread(uid, thread["id"], messages=[{"role": "user", "content": "two"}],
                                expected_revision=thread["revision"], command_id="edit-1", brief=True)
    again = chats.update_thread(uid, thread["id"], messages=[{"role": "user", "content": "two"}],
                                expected_revision=thread["revision"], command_id="edit-1", brief=True)

    assert "messages" not in saved and saved["revision"] == thread["revision"] + 1 and again == saved
    assert [m["content"] for m in chats.get_thread(uid, thread["id"])["messages"]] == ["two"]
    # The same thread.updated a full answer publishes: other tabs read the edit.
    [event] = events(uid, cursor)
    assert event["type"] == "thread.updated" and not event["payload"].get("labels_only")


def test_an_opened_project_chat_reads_its_instructions_file_without_the_body(fresh_db):
    from unittest.mock import AsyncMock

    from app import hosts, vault
    from tests.core.auth._support import PASSWORD, sign_in, web_client

    uid = make_user(password=PASSWORD)
    vault.unlock(uid, PASSWORD)
    host = hosts.add_host(uid, {"alias": "alpha", "hostname": "a.example.com", "username": "ada", "auth_type": "key",
                                "secret": "KEY", "passphrase": ""})
    project = hosts.add_project(uid, host["id"], {"name": "site", "remote_path": "/srv/site"})
    tid = chats.create_thread(uid, model="offline")["id"]
    db.execute("UPDATE chat_threads SET kind='project', host_id=?, project_id=? WHERE id=?", (host["id"], project["id"], pk(uid, tid)))

    with patch("app.workspace.load_project_agents", new=AsyncMock(return_value=("AGENTS.md", "Be kind.\n"))), web_client() as web:
        sign_in(web, uid)
        meta = web.get(f"/chat/threads/{tid}/project-agents?meta=1").json()
        full = web.get(f"/chat/threads/{tid}/project-agents").json()

    assert full == {**meta, "body": "Be kind.\n"}
    assert meta["state"] == "loaded" and meta["name"] == "AGENTS.md" and "body" not in meta


def test_the_chat_page_carries_what_its_first_reads_asked_for(fresh_db):
    import re

    from tests.core.auth._support import sign_in, web_client

    uid = make_user()
    with web_client() as web:
        sign_in(web, uid)
        page = web.get("/chat")
        status = web.get("/notifications/status").json()

    assert page.status_code == 200, page.text[:500]
    config = json.loads(re.search(r'<script type="application/json" id="chat-config">(.*?)</script>', page.text, re.S).group(1))
    # static/notifications.js and chat/websetup.js read these instead of a request at load.
    assert config["notifications"] == status
    assert config["web_machines"] == (None if config["web"] else 0)
    assert all(isinstance(family["pool"], bool) for family in config["families"])


def test_the_sync_counts_the_archive_by_kind_without_listing_it(fresh_db):
    from tests.core.auth._support import sign_in, web_client

    uid = make_user()
    shelved = [chats.create_thread(uid, model="offline", title=f"Old {n}")["id"] for n in range(3)]
    chats.create_thread(uid, model="offline", title="Open")
    for tid in shelved:
        chats.update_thread(uid, tid, archived=True)
    db.execute("UPDATE chat_threads SET kind='project' WHERE id=?", (pk(uid, shelved[0]),))

    with web_client() as web:
        sign_in(web, uid)
        synced = web.get("/chat/sync").json()
        counted = web.get("/chat/threads?counts=1").json()
        listed = web.get("/chat/threads?archived=1").json()["archived"]

    assert synced["archived_counts"] == counted["archived_counts"] == {"chat": 2, "project": 1}
    assert [t["title"] for t in synced["threads"]] == ["Open"] and "archived" not in synced
    assert len(listed) == 3


def test_a_search_preview_of_a_long_run_of_blanks_or_brackets_is_read_at_once():
    from tests.core.helpers import quick

    for text in (" " * 100_000 + "x", "---" + " " * 100_000 + "x", "[" * 100_000):
        quick(chat_threads._message_text, {"content": text})
    table = "| a | b |\n|---|:--:|\n| 1 | 2 |\nsee [the docs](https://x.test/a) and ![pic](p.png)"
    assert chat_threads._message_text({"content": table}) == "a b --- :--: 1 2 see the docs and pic"


def test_search_preview_in_late_prose(fresh_db):
    uid = quick_user()
    prose = "filler words " * 400 + "see [the docs](https://example.test/a) then the compass tool"
    chats.create_thread(uid, model="offline", title="Prose", messages=[{"role": "assistant", "content": prose}])

    assert chats.search_threads(uid, "compass")[0]["snippet"].endswith("see the docs then the compass tool")


def test_provisional_title_cleans_markdown():
    assert chat_titles.provisional_title([{"role": "user", "content": "# **Plan** the garden"}]) == "Plan the garden"
