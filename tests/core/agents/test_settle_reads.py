"""Spawn traces settle from one batched read: a finished child's message and
request.agent, and for children that left no report their transcripts. A
child's message is read once per version, not on every open."""
from unittest.mock import patch

from app import chat_store, chats, db, mysql_compat

from ._support import child, coding_user, parent_and_thread


def test_children_without_a_report_settle_from_their_transcripts(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    quiet = [child(uid, thread, parent, description=f"worker {n}") for n in range(2)]
    for n, worker in enumerate(quiet):
        chat_store.save_turn_progress(worker["id"], [{"role": "user", "content": "inspect"},
                                                     {"role": "assistant", "content": f"REPORT {n}"}])
        chat_store.finish_run(worker["id"], {"content": "", "elapsedMs": 1_000}, "completed")
    failed = child(uid, thread, parent, description="broken")
    chat_store.finish_run(failed["id"], {"content": "", "error": "boom"}, "failed")
    live = child(uid, thread, parent, description="busy")
    messages = [{"tools": [{"name": "spawn_subagent", "child_id": run["id"], "status": "running", "summary": "stale"}
                           for run in (*quiet, failed, live)]}]

    with db.tx() as conn:
        chat_store.settle_spawn_traces(conn, uid, messages)

    first, second, broken, busy = messages[0]["tools"]
    assert (first["status"], first["summary"], first["agent_work_ms"]) == ("done", "REPORT 0", 1_000)
    assert (second["status"], second["summary"]) == ("done", "REPORT 1")
    assert broken["status"] == "error" and broken["error"] == "boom" and "boom" in broken["summary"]
    assert busy["status"] == "running" and "summary" not in busy


def _open(uid, thread_id, child_id):
    """The thread's spawn trace as an open shows it, plus the statements that
    read the child's message."""
    real = mysql_compat.Conn.native
    reads = []

    def native(conn, sql, args=()):
        if "FROM `chat_runs`" in sql and "`message`" in sql and child_id in (args or ()):
            reads.append(sql)
        return real(conn, sql, args)

    with patch.object(mysql_compat.Conn, "native", native):
        view = chats.get_thread(uid, thread_id)
    return next(t for m in view["messages"] for t in m.get("tools") or [] if t.get("name") == "spawn_subagent"), reads


def test_reopening_a_thread_settles_a_finished_child_without_reading_its_message_again(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    worker = child(uid, thread, parent)
    chat_store.finish_run(worker["id"], {"content": "REPORT", "elapsedMs": 3_000, "usage": {"gen_ms": 900},
                                         "tools": [{"name": "grep", "status": "done"}]}, "completed")
    chat_store.finish_run(parent["id"], {"content": "started it", "tools": [
        {"id": "t1", "name": "spawn_subagent", "child_id": worker["id"], "status": "running"}]}, "completed")

    first, reads = _open(uid, thread["id"], worker["id"])
    assert reads
    assert (first["status"], first["summary"], first["agent_tool_uses"], first["agent_gen_ms"]) == ("done", "REPORT", 1, 900)
    again, reads = _open(uid, thread["id"], worker["id"])
    assert reads == [] and again == first

    # Another version of the message is read again.
    message = {**chat_store.get_run(uid, worker["id"])["message"], "content": "NEW REPORT", "segments": []}
    db.execute("UPDATE chat_runs SET message=? WHERE id=?", (chat_store.dumps(message), worker["id"]))
    third, reads = _open(uid, thread["id"], worker["id"])
    assert reads and third["summary"] == "NEW REPORT"
