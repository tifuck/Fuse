"""Legacy questions saved before the ask_user tool was retired."""
from __future__ import annotations

import json

from . import db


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
    """Seed a legacy question from a saved reply for QA and tests."""
    conn.execute("DELETE FROM chat_questions WHERE thread_id=?", (thread_id,))
    found = question_of(message)
    if found:
        conn.execute(
            "INSERT INTO chat_questions(thread_id,user_id,message_id,question,options,created_at) VALUES(?,?,?,?,?,?)",
            (thread_id, user_id, str(message.get("id") or ""), found["question"],
             json.dumps(found["options"], ensure_ascii=False), db.now()))


def clear(conn, user_id: int, thread_id: int) -> bool:
    """Remove the chat's question; True when there was one."""
    return conn.execute("DELETE FROM chat_questions WHERE thread_id=? AND user_id=?", (thread_id, user_id)).rowcount > 0
