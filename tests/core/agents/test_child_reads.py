"""What the subagent tools read of a child: its run without the provider
transcript, and the transcript once, off the event loop, only when the child
left no written report."""
import json
import threading
from unittest.mock import AsyncMock, patch

from app import agents, chat_runs, chat_store, db
from tests.core.agents._support import child, coding_user, parent_and_thread
from tests.core.helpers import run_async


def _finished(uid, thread, parent, content="REPORT", **kw):
    row = child(uid, thread, parent, **kw)
    chat_store.save_turn_progress(row["id"], [{"role": "user", "content": "inspect"}, {"role": "assistant", "content": "FROM TRANSCRIPT"}])
    chat_store.finish_run(row["id"], {"content": content, "tools": []}, "completed")
    return row


def _reads(call):
    """(result, [(sql, on the event loop's thread)]) of one tool call."""
    real, seen = db.fetchone, []

    async def body():
        loop_thread = threading.get_ident()

        def fetchone(sql, *args, **kwargs):
            seen.append((sql, threading.get_ident() == loop_thread))
            return real(sql, *args, **kwargs)

        with patch.object(db, "fetchone", fetchone):
            return await call()

    return run_async(body()), seen


def test_subagent_tools_read_runs_without_their_transcripts(fresh_db):
    uid = coding_user(nested=True)
    thread, parent = parent_and_thread(uid)
    lead = child(uid, thread, parent, prompt="lead", allow_nested_spawn=True)
    worker = _finished(uid, thread, lead, allow_nested_spawn=True, description="worker")
    scope = {"thread_id": thread["id"], "scope_run_id": parent["id"]}
    args = json.dumps({"id": "worker"})

    def spawn():
        return agents.spawn(user={"id": uid}, request=None, parent_run_id=parent["id"], thread_id=thread["id"],
                            arguments=json.dumps({"prompt": "go", "description": "new"}))

    with patch.object(chat_runs, "start", new=AsyncMock(return_value=None)):
        for call in (lambda: agents.get_output(user_id=uid, arguments=args, parent_run_id=parent["id"], **scope),
                     lambda: agents.kill(user_id=uid, arguments=args, **scope), spawn):
            (_, rec), seen = _reads(call)
            assert rec["status"] != "error", rec
            assert seen and not [sql for sql, _ in seen if "SELECT * FROM chat_runs" in sql or "provider_messages" in sql]


def test_a_child_without_a_report_reads_its_transcript_once_off_the_event_loop(fresh_db):
    uid = coding_user()
    thread, parent = parent_and_thread(uid)
    quiet = _finished(uid, thread, parent, content="")

    async def finishes_at_once(_request, _user, row):
        chat_store.save_turn_progress(row["id"], [{"role": "user", "content": "go"}, {"role": "assistant", "content": "FROM TRANSCRIPT"}])
        chat_store.finish_run(row["id"], {"content": "", "tools": []}, "completed")

    def join():
        return agents.get_output(user_id=uid, arguments=json.dumps({"id": quiet["id"]}), thread_id=thread["id"],
                                 parent_run_id=parent["id"])

    def spawn():
        return agents.spawn(user={"id": uid}, request=None, parent_run_id=parent["id"], thread_id=thread["id"],
                            arguments=json.dumps({"prompt": "go", "description": "new"}))

    with patch.object(chat_runs, "start", side_effect=finishes_at_once):
        for call in (join, spawn):
            (text, rec), seen = _reads(call)
            assert "FROM TRANSCRIPT" in text and rec["summary"] == "FROM TRANSCRIPT"
            on_loop = [loop for sql, loop in seen if sql.startswith("SELECT provider_messages")]
            assert on_loop == [False]
