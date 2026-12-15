"""Unsent composer text, kept per user so every device shows the same drafts.

A key is a thread's public id, "" for the unsent new chat, or
"p:<host>:<project>" for an unsent project session (static/chat/state.js
draftKey). "stash:<id>" rows are stashed prompts (static/chat/composer/slash.js).
Attachments stay in the tab that picked them.
"""
from __future__ import annotations

from . import chat_tx, db
from .chat_schema import CONTENT_MAX, ChatValidationError

KEY_MAX = 191
# Drafts and stashed prompts per user: every save is an event and /chat loads
# them all.
DRAFTS_MAX = 200
# Characters across all of them: every /chat/sync carries the whole set.
DRAFTS_TOTAL_MAX = 1_000_000


def list_drafts(user_id: int, conn=None) -> dict:
    sql, args = "SELECT draft_key,text FROM chat_drafts WHERE user_id=?", (user_id,)
    rows = conn.execute(sql, args).fetchall() if conn is not None else db.fetchall(sql, args)
    return {row["draft_key"]: row["text"] for row in rows}


def lock_drafts(conn, user_id: int) -> None:
    # Share the per-user event lock with thread deletions, which take it
    # before deleting drafts. Acquire it before the first snapshot read so
    # concurrent saves see each other's admission, even for an empty set.
    conn.execute("INSERT INTO chat_event_cursors(user_id,cursor) VALUES(?,0)"
                 " ON CONFLICT(user_id) DO UPDATE SET cursor=chat_event_cursors.cursor", (user_id,))


def set_draft(user_id: int, key, text, origin="", *, if_empty: bool = False) -> None:
    if not isinstance(key, str) or len(key) > KEY_MAX or any(ord(ch) < 32 for ch in key):
        raise ChatValidationError("invalid draft key")
    if not isinstance(text, str) or len(text) > CONTENT_MAX:
        raise ChatValidationError("draft text must be a string of at most %d characters" % CONTENT_MAX)
    origin = str(origin or "")[:64]
    with chat_tx.transaction() as conn:
        lock_drafts(conn, user_id)
        exists = conn.execute("SELECT 1 FROM chat_drafts WHERE user_id=? AND draft_key=?", (user_id, key)).fetchone()
        if if_empty and exists:
            raise ChatValidationError("a draft already exists", 409)
        if text.strip():
            if not exists \
                    and conn.execute("SELECT COUNT(*) AS n FROM chat_drafts WHERE user_id=?",
                                     (user_id,)).fetchone()["n"] >= DRAFTS_MAX:
                raise ChatValidationError("too many saved drafts (%d): send or clear some first" % DRAFTS_MAX)
            sizes = conn.execute(
                """SELECT COALESCE(SUM(CHAR_LENGTH(text)),0) AS total,
                          COALESCE(SUM(CASE WHEN draft_key=? THEN CHAR_LENGTH(text) ELSE 0 END),0) AS mine
                   FROM chat_drafts WHERE user_id=?""", (key, user_id)).fetchone()
            # A save that does not grow its draft always lands, so trimming stays possible.
            if len(text) > sizes["mine"] and sizes["total"] - sizes["mine"] + len(text) > DRAFTS_TOTAL_MAX:
                raise ChatValidationError("saved drafts are too large (at most %d characters in all): send or clear some first"
                                          % DRAFTS_TOTAL_MAX, 413)
            conn.execute(
                """INSERT INTO chat_drafts(user_id,draft_key,text,updated_at) VALUES(?,?,?,?)
                   ON CONFLICT(user_id,draft_key) DO UPDATE SET text=excluded.text,updated_at=excluded.updated_at""",
                (user_id, key, text, db.now()),
            )
        else:
            text = ""
            conn.execute("DELETE FROM chat_drafts WHERE user_id=? AND draft_key=?", (user_id, key))
        chat_tx.event(conn, user_id, "draft.updated", payload={"key": key, "text": text, "origin": origin})
