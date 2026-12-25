"""Queued composer messages, held by the server so they send with no tab open.

The composer queues a message while a turn runs. The tab keeps a copy for
display (static/chat/turns/queue.js) and mirrors every item here. Each change
sends queue.updated, and every device showing the chat reads items(). When the
thread's root run ends, the wake path (chat_runs.start_queued) starts the
first item that is not held as the user's own turn, command id `<id>:turn`,
so a tab sending the same item at the same moment is deduped by the command
ledger. A user Stop holds what is queued then; held items wait for Send now.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from . import chat_tx, db
from .chat_schema import (CONTENT_MAX, ChatValidationError, _text, clip_context, parse_attachments,
                          parse_reasoning_effort, parse_thread_tools)

ID_MAX = 100
PER_THREAD = 50
PER_THREAD_BYTES = 32 * 1024 * 1024  # Stored JSON, including attachments and held handoffs.


def command_id(item_id: str) -> str:
    return item_id + ":turn"


def _check_id(item_id):
    if not isinstance(item_id, str) or not item_id or len(item_id) > ID_MAX or any(ord(ch) <= 32 for ch in item_id):
        raise ChatValidationError("invalid queue item id")


def _changed(conn, user_id: int, thread_id: int) -> None:
    """Every device showing the chat reads its queue again."""
    chat_tx.event(conn, user_id, "queue.updated", thread_id, {})


def items(user_id: int, thread_id: int, have=()) -> list[dict]:
    """The user's queued messages in send order. Ids in ``have`` come without
    their text and attachments: that reader holds them already. The
    assistant's own messages are not the user's to edit here."""
    # One snapshot: sort only metadata and fetch bodies by the missing ids
    # in this queue, never by an unbounded list supplied by the reader.
    with db.tx() as conn:
        rows = conn.execute("SELECT id, priority, created, held FROM chat_queue WHERE thread_id=? AND user_id=? "
                            "AND id NOT LIKE 'as-%' ORDER BY priority DESC, created, id", (thread_id, user_id))
        out = {row["id"]: {**row, "held": bool(row["held"])} for row in rows}
        missing = [item_id for item_id in out if item_id not in have]
        if not missing:
            return list(out.values())
        marks = ",".join("?" for _ in missing)
        bodies = conn.execute(f"SELECT id, body FROM chat_queue WHERE thread_id=? AND user_id=? AND id IN ({marks})",
                              (thread_id, user_id, *missing)).fetchall()
    for row in bodies:
        body = json.loads(row["body"])
        out[row["id"]].update(text=body["text"], attachments=body["attachments"])
    return list(out.values())


def put(user_id: int, thread_id: int, raw: dict, *, release: bool = False):
    """Insert or update one item. Returns whether it is held, or None when its
    id was already settled (sent or cancelled)."""
    item_id = raw.get("id")
    _check_id(item_id)
    if item_id.startswith("as-") and not raw.get("_assistant"):
        raise ChatValidationError("queue item ids starting with as- are reserved for the assistant")
    text = _text(raw.get("text") if raw.get("text") is not None else "", "text", CONTENT_MAX)
    attachments = parse_attachments(raw.get("attachments"), strict=True)
    if not text.strip() and not attachments:
        raise ChatValidationError("text cannot be empty")
    body = {
        "text": text,
        "attachments": attachments,
        "model": _text(raw["model"], "model", 200) if raw.get("model") is not None else None,
        "tools": parse_thread_tools(raw["tools"], strict=True) if raw.get("tools") is not None else None,
        "context": clip_context(raw["context"], strict=True) if raw.get("context") is not None else None,
        "reasoning_effort": parse_reasoning_effort(raw.get("reasoning_effort"), strict=True),
    }
    order = [raw.get("priority") or 0, raw.get("created") or 0]
    if any(type(value) is not int or not 0 <= value < 2 ** 62 for value in order):
        raise ChatValidationError("priority and created must be non-negative integers")
    with chat_tx.transaction() as conn:
        # Serialize with delete and turn admission before reading the ledger:
        # no snapshot predating their commit may resurrect an item.
        thread = conn.execute("SELECT created_at, public_id, project_id, host_id, kind, archived FROM chat_threads "
                              "WHERE id=? AND user_id=?" + db.for_update(conn), (thread_id, user_id)).fetchone()
        if not thread:
            raise ChatValidationError("chat not found", 404)
        if conn.execute("SELECT 1 FROM chat_commands WHERE user_id=? AND command_id=?",
                        (user_id, command_id(item_id))).fetchone():
            conn.execute("DELETE FROM chat_queue WHERE thread_id=? AND id=? AND user_id=?", (thread_id, item_id, user_id))
            return None
        if raw.get("_assistant"):
            from . import assistant_actions

            assistant_actions.admit_queued(conn, user_id, thread, item_id, body)
        # The thread lock serializes body and priority changes. Only Send now
        # (higher priority) or an explicit release at equal priority can
        # replace the settings; a late mirror never needs to write its body.
        current = conn.execute("SELECT priority, OCTET_LENGTH(body) AS size FROM chat_queue WHERE thread_id=? AND id=?",
                               (thread_id, item_id)).fetchone()
        payload = None
        if not current or order[0] > current["priority"] or (release and order[0] == current["priority"]):
            payload = json.dumps(body, ensure_ascii=True)
            # Count all rows, including held and assistant messages. A queue
            # from before the byte limit may still shrink or drain.
            if not current or len(payload) > current["size"]:
                others = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(OCTET_LENGTH(body)),0) AS used "
                                      "FROM chat_queue WHERE thread_id=? AND id<>?", (thread_id, item_id)).fetchone()
                if (not current and others["n"] >= PER_THREAD) or others["used"] + len(payload) > PER_THREAD_BYTES:
                    raise ChatValidationError("queue is full", 413)
        if current:
            # Stop can set held without the thread lock. Keep it until a release.
            updated = conn.execute(
                "UPDATE chat_queue SET body=COALESCE(?,body), priority=MAX(priority,?), "
                + ("held=0, " if release else "") + "updated_at=? WHERE thread_id=? AND id=?",
                (payload, order[0], db.now(), thread_id, item_id),
            )
            if not updated.rowcount:
                return None  # Retired since the read.
        else:
            # A browser copy and its chat can both outlive a command receipt.
            # Without proof this is new, wait for explicit Send now. Server-only
            # messages have no client timestamp and are never mirrored back.
            cutoff = datetime.now(timezone.utc) - timedelta(days=chat_tx.COMMAND_RECEIPT_DAYS)
            stale = not release and "created" in raw and order[1] <= cutoff.timestamp() * 1000 \
                and thread["created_at"] <= cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
            conn.execute(
                "INSERT INTO chat_queue(thread_id,id,user_id,body,priority,created,held,updated_at) VALUES(?,?,?,?,?,?,?,?)",
                (thread_id, item_id, user_id, payload, order[0], order[1], int(stale), db.now()),
            )
        held = conn.execute("SELECT held FROM chat_queue WHERE thread_id=? AND id=?" + db.for_update(conn),
                            (thread_id, item_id)).fetchone()["held"]
        if release or held or item_id.startswith("as-"):
            chat_tx._board_changed(user_id)
        _changed(conn, user_id, thread_id)
    return bool(held)


def delete(user_id: int, thread_id: int, item_id: str) -> None:
    """Cancel even a mirror that hasn't arrived yet. Compete for the same
    unique command as start_turn, so a turn already selected but not yet
    committed must roll back if Cancel wins. If it won, return a conflict."""
    _check_id(item_id)
    with chat_tx.transaction() as conn:
        if not chat_tx.lock_thread_id(conn, thread_id, user_id):
            return
        ident = command_id(item_id)
        fingerprint, previous = chat_tx.command(conn, user_id, ident, ["cancel_queue", thread_id])
        if previous is None:
            chat_tx.remember(conn, user_id, ident, fingerprint, {"thread_id": thread_id, "cancelled": True})
            chat_tx._board_changed(user_id)
        conn.execute("DELETE FROM chat_queue WHERE thread_id=? AND id=? AND user_id=?", (thread_id, item_id, user_id))
        _changed(conn, user_id, thread_id)


def retire(user_id: int, thread_id: int, item_id: str) -> None:
    """The turn committed its receipt, so only its queue row remains."""
    with chat_tx.transaction() as conn:
        conn.execute("DELETE FROM chat_queue WHERE thread_id=? AND id=? AND user_id=?", (thread_id, item_id, user_id))
        _changed(conn, user_id, thread_id)


def hold(user_id: int, thread_id: int, item_id: str | None = None, *, before: int | None = None) -> bool:
    """Hold one item, or what a user Stop holds: everything queued by the
    click (`before`, the tab's clock like `created`). Typed while stopping is
    a new instruction and still sends."""
    with chat_tx.transaction() as conn:
        if item_id is not None:
            updated = conn.execute("UPDATE chat_queue SET held=1 WHERE thread_id=? AND id=? AND user_id=?", (thread_id, item_id, user_id))
        elif before is not None:
            updated = conn.execute("UPDATE chat_queue SET held=1 WHERE thread_id=? AND user_id=? AND created<=?", (thread_id, user_id, before))
        else:
            updated = conn.execute("UPDATE chat_queue SET held=1 WHERE thread_id=? AND user_id=?", (thread_id, user_id))
        if updated.rowcount:
            chat_tx._board_changed(user_id)
            _changed(conn, user_id, thread_id)
    return bool(updated.rowcount)


def next_item(user_id: int, thread_id: int) -> dict | None:
    """The item that sends next: Send now's priority first, then queue order
    (the tab sorts the same way, static/chat/turns/queue-store.js)."""
    row = db.fetchone(
        """SELECT id, body FROM chat_queue WHERE thread_id=? AND user_id=? AND held=0
           ORDER BY priority DESC, created, id LIMIT 1""",
        (thread_id, user_id),
    )
    return {"id": row["id"], **json.loads(row["body"])} if row else None


def eligible(conn, user_id, thread, item_id, selected) -> bool:
    """Recheck selection under the turn's thread lock. Stop updates held
    directly, so lock the queue row as well until admission commits."""
    columns = "held, body" if item_id.startswith("as-") else "held"
    row = conn.execute(f"SELECT {columns} FROM chat_queue WHERE thread_id=? AND id=? AND user_id=?" + db.for_update(conn),
                       (thread["id"], item_id, user_id)).fetchone()
    if not row or row["held"]:
        return False
    if item_id.startswith("as-"):
        from . import assistant_actions

        if json.loads(row["body"]) != selected:
            raise ChatValidationError("Queued message changed. Review the chat instead.", 409)
        try:
            assistant_actions.admit_queued(conn, user_id, thread, item_id, selected)
        except assistant_actions.ActionError as exc:
            raise ChatValidationError(str(exc), 409) from None
    return True


def outcome(user_id, thread_id, item_id):
    """A late mirror or a Stop racing admission: distinguish the cancel
    tombstone from an actual turn receipt before reporting delivery."""
    receipt = db.fetchone("SELECT result FROM chat_commands WHERE user_id=? AND command_id=?",
                          (user_id, command_id(item_id)))
    if receipt:
        result = json.loads(receipt["result"])
        if result.get("cancelled"):
            raise ChatValidationError("queued message was cancelled", 409)
        if result.get("thread_id") != thread_id or not (result.get("run_id") or result.get("message_id")):
            raise ChatValidationError("command_id already used for a different request", 409)
        return True, False
    row = db.fetchone("SELECT held FROM chat_queue WHERE thread_id=? AND id=? AND user_id=?",
                      (thread_id, item_id, user_id))
    return False, bool(row and row["held"])


def pending_threads() -> list[dict]:
    return [dict(row) for row in db.fetchall("SELECT DISTINCT user_id, thread_id FROM chat_queue WHERE held=0")]
