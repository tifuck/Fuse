"""Read and dismiss questions saved before the ask_user tool was retired."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from . import chat_tx, db

# Older questions leave the board (and the header's count); the chat keeps them.
STALE_DAYS = 14


def question_of(message) -> dict | None:
    """{question, options} when this assistant message's turn ended on ask_user."""
    tools = message.get("tools") if isinstance(message, dict) else None
    if not isinstance(tools, list):
        return None
    top = [t for t in tools if isinstance(t, dict) and not t.get("parent")]
    last = top[-1] if top else None
    if not last or last.get("name") != "ask_user" or last.get("status") != "done" or not last.get("ends_turn"):
        return None
    question, options = last.get("question"), last.get("options")
    if not isinstance(question, str) or not question or not isinstance(options, list) or not options:
        return None
    return {"question": question, "options": [str(o) for o in options]}


def settle(conn, user_id: int, thread_id: int, message) -> None:
    """Seed a legacy board item from a saved reply for QA and tests."""
    conn.execute("DELETE FROM chat_questions WHERE thread_id=?", (thread_id,))
    found = question_of(message)
    if found:
        conn.execute(
            "INSERT INTO chat_questions(thread_id,user_id,message_id,question,options,created_at) VALUES(?,?,?,?,?,?)",
            (thread_id, user_id, str(message.get("id") or ""), found["question"],
             json.dumps(found["options"], ensure_ascii=False), db.now()))


def clear(conn, user_id: int, thread_id: int) -> bool:
    """Remove the chat's question; True when there was one (the board changed)."""
    gone = conn.execute("DELETE FROM chat_questions WHERE thread_id=? AND user_id=?", (thread_id, user_id)).rowcount > 0
    if gone:
        chat_tx._board_changed(user_id)
    return gone


def open_rows(conn, user_id: int) -> list:
    """The board's questions: open chats only, newer than STALE_DAYS."""
    since = (datetime.now(timezone.utc) - timedelta(days=STALE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return conn.execute(
        """SELECT q.thread_id, q.message_id, q.question, q.options, q.created_at FROM chat_questions q
           JOIN chat_threads t ON t.id=q.thread_id AND t.archived=0
           WHERE q.user_id=? AND q.created_at>=? ORDER BY q.created_at DESC LIMIT 50""", (user_id, since)).fetchall()


def options_of(row) -> list[str]:
    try:
        value = json.loads(row["options"] or "[]")
    except (TypeError, ValueError):
        return []
    return [str(o) for o in value] if isinstance(value, list) else []


def dismiss(user_id: int, public_id: str) -> bool:
    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT id FROM chat_threads WHERE user_id=? AND public_id=?", (user_id, public_id)).fetchone()
        return bool(row) and clear(conn, user_id, int(row["id"]))
