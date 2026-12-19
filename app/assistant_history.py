"""The assistant's permanent transcript, independent of the live chat window."""
from __future__ import annotations

from . import assistant, assistant_memory, chat_schema, chat_threads, db


def _thread(conn, uid):
    return conn.execute("SELECT t.id,t.revision FROM assistant_profiles p JOIN chat_threads t "
                        "ON t.id=p.thread_id AND t.user_id=p.user_id WHERE p.user_id=? AND t.kind='assistant'",
                        (uid,)).fetchone()


def _boundary(conn, uid, tid, before):
    row = conn.execute("SELECT seq FROM assistant_messages WHERE thread_id=? AND user_id=? AND message_id=?",
                       (tid, uid, before)).fetchone()
    if row:
        return row["seq"]
    # The live window can start with an automatic prompt, empty reply or a
    # turn still in progress. Those rows have no archive sequence of their own.
    thread = conn.execute("SELECT messages FROM chat_threads WHERE id=? AND user_id=?", (tid, uid)).fetchone()
    rows = chat_schema.stored_messages(thread["messages"]) if thread else None
    index = next((i for i, msg in enumerate(rows or []) if msg["id"] == before), None)
    if index is None:
        raise assistant.AssistantError("History message not found", 404)
    following = assistant_memory._by_id(conn, tid, [m["id"] for m in rows[index + 1:]], "seq")
    return min((m["seq"] for m in following.values()), default=None)


def page(uid: int, before: str = "", limit: int = 40) -> dict:
    """Up to limit settled messages, oldest first, excluding the display cursor."""
    if not isinstance(before, str) or len(before) > 200 or (before and not before.strip()) or not chat_schema._utf8_clean(before):
        raise assistant.AssistantError("Invalid history cursor")
    if type(limit) is not int or not 1 <= limit <= 100:
        raise assistant.AssistantError("History limit must be between 1 and 100")
    with db.tx() as conn:
        thread = _thread(conn, uid)
        if not thread:
            return {"messages": [], "more": False}
        tid = thread["id"]
        boundary = _boundary(conn, uid, tid, before) if before else None
        sql = ("SELECT message_id AS id,role,text AS content,created_at FROM assistant_messages "
               "WHERE thread_id=? AND user_id=?")
        args = [tid, uid]
        if boundary is not None:
            sql += " AND seq<?"
            args.append(boundary)
        rows = conn.execute(sql + " ORDER BY seq DESC LIMIT ?", (*args, limit + 1)).fetchall()
    return {"messages": [dict(row) for row in reversed(rows[:limit])], "more": len(rows) > limit}


def clear(uid: int) -> None:
    """Delete only the user's assistant thread. Its memory and archive cascade;
    the normal thread delete also removes runs, frozen prompts and events."""
    from . import chat_children, chat_run_state

    # Resuming a stopped run doesn't advance the thread revision. Serialize
    # the active check and delete with admission, including those resumes.
    with chat_run_state._root_admission_lock, chat_children._child_admission_lock:
        with db.tx() as conn:
            thread = _thread(conn, uid)
            if not thread:
                return
            if conn.execute("SELECT 1 FROM chat_runs WHERE thread_id=? AND status IN ('queued','running') LIMIT 1",
                            (thread["id"],)).fetchone():
                raise assistant.AssistantError("Stop the active assistant turn before clearing history", 409)
        try:
            deleted = chat_threads.delete_thread(uid, thread["id"], expected_revision=thread["revision"])
        except chat_schema.ChatValidationError as exc:
            raise assistant.AssistantError(exc.detail, exc.status_code) from None
    if not deleted:
        raise assistant.AssistantError("Assistant history changed. Reload and try again.", 409)
