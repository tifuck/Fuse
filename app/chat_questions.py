"""A chat's open question: the agent's closing ask_user call, kept so the
assistant's board can show it (docs/assistant.md › Questions).

A turn that ends on ask_user (the runtime stops the turn there and marks the
call's trace ends_turn) leaves one question on its chat. It is the chat's only
question: finishing the next root turn replaces or removes it, starting any
turn removes it, an edit of the transcript removes it, and so does a dismiss
from the board. The chat itself reads the question from its last message; this
row is only what the board lists, so the board never reads a transcript.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from . import chat_tx, db

QUESTION_MAX = 200
OPTION_MAX = 40
# Options fill the composer's one line, so they stay a few words.
OPTION_WORDS = 5
OPTIONS_MIN = 2
OPTIONS_MAX = 4
# Older questions leave the board (and the header's count); the chat keeps them.
STALE_DAYS = 14

ALONE_ERROR = ("ask_user must be the only call in its step. Finish the other work first, then call ask_user alone "
               "as the very last step of the turn.")


def validate(args: dict) -> tuple[str, list[str]] | str:
    """(question, options), or the error the model gets."""
    question = " ".join(str(args.get("question") or "").split())
    if not question or len(question) > QUESTION_MAX:
        return f"question must be 1 to {QUESTION_MAX} characters"
    options = args.get("options")
    if not isinstance(options, list) or not OPTIONS_MIN <= len(options) <= OPTIONS_MAX or not all(
            isinstance(o, str) and o.strip() and len(" ".join(o.split())) <= OPTION_MAX and len(o.split()) <= OPTION_WORDS
            for o in options):
        return (f"options must be {OPTIONS_MIN} to {OPTIONS_MAX} short answers, each at most {OPTION_WORDS} words "
                f"and {OPTION_MAX} characters")
    options = [" ".join(o.split()) for o in options]
    if len({o.lower() for o in options}) != len(options):
        return "options must differ from each other"
    return question, options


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
    """A root turn finished on this chat: its question (or none) is now the chat's."""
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
