"""A work poll reads output only for unseen results and an active message once per version."""
from app import chat_store, db, mysql_compat
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import make_user, quick_user
from tests.core.tools._support import new_run, new_thread


def _finished(uid, tid, ident, *, background=False):
    db.execute(
        "INSERT INTO command_jobs (id,user_id,host_id,thread_id,command,background,timeout_ms,status,`out`,created_at,finished_at)"
        " VALUES (?,?,1,?,'make',?,60000,'completed',?,?,?)",
        (ident, uid, tid, int(background), ident, db.now(), db.now()),
    )


def _message(ident):
    return {"tools": [{"name": "run_terminal_command", "job_id": ident, "status": "running"}]}


def test_work_excludes_held_jobs_before_reading_recent_and_historical_output(fresh_db, monkeypatch):
    uid = make_user()
    thread, tid = new_thread(uid)
    _finished(uid, tid, "recent", background=True)
    _finished(uid, tid, "history")
    _finished(uid, tid, "new", background=True)
    db.execute("UPDATE chat_threads SET messages=?, revision=revision+1 WHERE id=?",
               (chat_store.dumps([_message("history")]), tid))
    read = []
    real = mysql_compat.Conn.native

    def native(conn, sql, args=()):
        cursor = real(conn, sql, args)
        if "FROM `command_jobs`" in sql:
            read.append(cursor.rowcount)
        return cursor

    with web_client() as web:
        sign_in(web, uid)
        monkeypatch.setattr(mysql_compat.Conn, "native", native)
        work = web.get(f"/chat/threads/{thread['id']}/work?agents=0&done=recent,history").json()

    assert [item["output"] for item in work["recent"]] == ["new"]
    assert sum(read) == 1


def test_active_job_ids_follow_the_message_digest_not_the_pages_done_list(fresh_db, monkeypatch):
    uid = quick_user()
    _, tid, run = new_run(uid)
    reads = []
    real = mysql_compat.Conn.native

    def native(conn, sql, args=()):
        if "FROM `chat_runs`" in sql and "`message`" in sql:
            reads.append(sql)
        return real(conn, sql, args)

    monkeypatch.setattr(mysql_compat.Conn, "native", native)
    for n, ident in enumerate(("first", "second"), 1):
        _finished(uid, tid, ident)
        db.execute("UPDATE chat_runs SET message=? WHERE id=?", (chat_store.dumps(_message(ident)), run))
        assert chat_store.historical_command_jobs(uid, tid, done={ident}) == []
        assert [job["id"] for job in chat_store.historical_command_jobs(uid, tid)] == [ident]
        assert len(reads) == n
