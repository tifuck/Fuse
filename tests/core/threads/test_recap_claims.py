"""Recap workers read large histories only when the job can use them."""
from datetime import datetime, timezone
from unittest.mock import patch

from app import chat_recaps, chat_store, chats, command_jobs, db, mysql_compat
from tests.core.helpers import quick_user


def _turn(uid):
    thread = chats.create_thread(uid, model="offline")
    run = chat_store.start_turn(uid, thread["id"], "Finish this", thread["revision"], None)["run"]
    job = db.fetchone("SELECT id,thread_id FROM chat_recaps WHERE user_id=? AND state='pending'", (uid,))
    return run["id"], job["id"], job["thread_id"]


def test_compaction_blocks_automatic_recaps_and_retires_late_results(fresh_db):
    uid = quick_user()
    chats.set_user_context(uid, suggestions=True)
    run, job, thread = _turn(uid)
    chat_store.finish_run(run, {"content": "x" * chat_recaps.MIN_CONTEXT_CHARS}, "completed")
    with patch("app.chat_runtime.compacting", return_value=True):
        assert chat_recaps.claim(job) is None
    db.execute("UPDATE chat_recaps SET next_at='' WHERE id=?", (job,))
    claimed = chat_recaps.claim(job)
    with chat_store.transaction() as conn:
        chat_store.event(conn, uid, "compaction.done", thread, {})
    chat_recaps.finish(claimed, {"recap": "Old recap", "next": []})
    assert db.fetchone("SELECT state FROM chat_recaps WHERE id=?", (job,))["state"] == "skipped"


def test_busy_and_newly_idle_claims_skip_heavy_reads(fresh_db):
    run, job, _ = _turn(quick_user())
    real = mysql_compat.Conn.native
    reads = []

    def native(conn, sql, args=()):
        if ("FROM `chat_threads`" in sql and "`messages`" in sql) or "SELECT * FROM `users`" in sql:
            reads.append(sql)
        return real(conn, sql, args)

    with patch.object(mysql_compat.Conn, "native", native):
        assert chat_recaps.claim(job) is None
    chat_store.finish_run(run, {"content": "x" * chat_recaps.MIN_CONTEXT_CHARS}, "completed")
    with patch.object(mysql_compat.Conn, "native", native):
        assert chat_recaps.claim(job) is None
        assert not reads
        db.execute("UPDATE chat_recaps SET quiet_since='2020-01-01T00:00:00Z',next_at='' WHERE id=?", (job,))
        assert chat_recaps.claim(job)["recap"]
        assert len(reads) == 1


def test_terminal_event_wakes_suggestions_even_after_a_lease_expired_busy(fresh_db):
    uid = quick_user()
    chats.set_user_context(uid, suggestions=True)
    run, job, _ = _turn(uid)
    db.execute("UPDATE chat_recaps SET state='generating',lease_token='old',attempts=1,next_at='' WHERE id=?", (job,))
    assert chat_recaps.claim(job) is None
    chat_store.finish_run(run, {"content": "Done"}, "completed")
    assert chat_recaps.claim(job)["next"]


def test_receipt_without_another_terminal_event_gets_a_bounded_recheck(fresh_db):
    uid = quick_user()
    chats.set_user_context(uid, suggestions=True)
    run, job, thread = _turn(uid)
    chat_store.finish_run(run, {"content": "Done"}, "completed")
    db.execute("INSERT INTO command_jobs (id,user_id,host_id,thread_id,command,timeout_ms,status,notify,created_at) "
               "VALUES ('receipt',?,0,?,'example',1000,'completed',1,?)", (uid, thread, db.now()))
    with patch.object(chat_recaps, "datetime") as clock:
        clock.now.return_value = datetime(2099, 1, 1, tzinfo=timezone.utc)
        assert chat_recaps.claim(job) is None
    due = db.fetchone("SELECT next_at FROM chat_recaps WHERE id=?", (job,))["next_at"]
    assert "2099-01-01T00:00:02Z" < due <= "2099-01-01T00:01:00Z"
    command_jobs.mark_delivered(["receipt"], user_id=uid, thread_id=thread)
    with patch.object(db, "now", return_value=due):
        assert chat_recaps.claim(job)["next"]
