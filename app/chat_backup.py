"""Personal backups of saved transcripts, not executable run or machine state."""
from __future__ import annotations

import hashlib
import hmac
import json
import zipfile

from . import chat_tx, db, hosts
from .chat_schema import ChatValidationError, TITLE_MAX, parse_thread_tools
from .config import settings

MAX_BYTES = 1024 ** 3
_FORMAT = "fuse-chats-v1"
_TAG_SIZE = 64


def _signature(file, user_id: int) -> bytes:
    # The last 64 bytes are the ZIP comment. Authenticate everything else before
    # letting even the ZIP directory parser see an upload.
    mac = hmac.new(settings.app_secret.encode(), f"{_FORMAT}\0{user_id}\0".encode(), hashlib.sha256)
    remaining = file.seek(0, 2) - _TAG_SIZE
    file.seek(0)
    while remaining > 0:
        chunk = file.read(min(remaining, 1024 * 1024))
        mac.update(chunk)
        remaining -= len(chunk)
    return mac.hexdigest().encode()


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def export_chats(user_id: int, file) -> int:
    with zipfile.ZipFile(file, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive, db.tx() as conn:
        archive.comment = b"0" * _TAG_SIZE
        conn.execute("BEGIN")
        rows = conn.execute(
            """SELECT t.id, t.public_id, t.title, t.model, t.created_at, t.updated_at, t.archived,
                      t.archived_by_project, t.pinned, t.pin_order, t.memory_off, t.context, t.tools, t.kind,
                      t.project_id, t.host_id, p.name AS project_name
               FROM chat_threads t LEFT JOIN user_projects p ON p.id=t.project_id AND p.user_id=t.user_id
               WHERE t.user_id=? ORDER BY t.id""", (user_id,),
        ).fetchall()
        saved = 0
        for index, row in enumerate(rows):
            # One transcript at a time: a single chat can hold tens of MB of inline attachments.
            chat = dict(row)
            if chat["kind"] != "project":
                chat["kind"] = "chat"
            raw = conn.execute("SELECT messages FROM chat_threads WHERE user_id=? AND id=?",
                               (user_id, chat.pop("id"))).fetchone()["messages"]
            chat["tools"] = parse_thread_tools(chat["tools"])
            try:
                chat["messages"] = json.loads(raw)
                if not isinstance(chat["messages"], list):
                    raise ValueError
                chat["digest"] = hashlib.sha256(raw.encode()).hexdigest()
                archive.writestr(f"chats/{saved}.json", _json(chat))
                saved += 1
            except (ValueError, RecursionError):
                # A damaged row must not prevent recovery of the other chats.
                chat.pop("messages", None)
                chat["raw_messages"] = raw
                archive.writestr(f"unreadable/{index}.json", _json(chat))
            if file.tell() > MAX_BYTES:
                raise ChatValidationError("Chat backup exceeds 1 GiB.", 413)
        archive.writestr("manifest.json", _json({"format": _FORMAT, "created_at": db.now(),
                                                 "chats": saved, "unreadable": len(rows) - saved}))
    size = file.tell()
    if size > MAX_BYTES:
        raise ChatValidationError("Chat backup exceeds 1 GiB.", 413)
    tag = _signature(file, user_id)
    file.write(tag)
    file.seek(0)
    return size


def _restore_chat(conn, user_id, chat, now):
    messages = _json(chat["messages"])
    digest = hashlib.sha256(messages.encode()).hexdigest()
    public = chat["public_id"]
    # A changed (possibly corrupt) transcript stays in place. Follow the same
    # sequence of copy ids on retry, even if a previous restore was damaged.
    while True:
        existing = conn.execute(
            "SELECT SHA2(messages,256) AS digest FROM chat_threads WHERE user_id=? AND public_id=?",
            (user_id, public),
        ).fetchone()
        if existing and existing["digest"] in (chat["digest"], digest):
            return "skipped"
        if not existing and public != chat["public_id"]:
            break
        public = "r" + hashlib.sha256(f"{user_id}:{public}:{digest}".encode()).hexdigest()[:31]

    project = None
    title = chat["title"]
    if chat["kind"] == "project":
        project = conn.execute(
            """SELECT p.id, p.host_id, p.archived FROM user_projects p JOIN user_hosts h ON h.id=p.host_id
               WHERE p.id=? AND p.host_id=? AND p.user_id=? AND h.user_id=?""" + db.for_update(conn),
            (chat["project_id"], chat["host_id"], user_id, user_id),
        ).fetchone()
        if not project and chat["project_name"]:
            title = f"[{chat['project_name']}] {title}"[:TITLE_MAX]
    by_project = bool(project and project["archived"] and (not chat["archived"] or chat["archived_by_project"]))
    archived = by_project or bool(chat["archived"] and not chat["archived_by_project"])
    tid = conn.execute("INSERT INTO chat_thread_ids DEFAULT VALUES").lastrowid
    conn.execute("DELETE FROM chat_thread_ids WHERE id=?", (tid,))
    conn.execute(
        """INSERT INTO chat_threads (id, user_id, public_id, title, title_state, model, messages, context, tools,
           created_at, updated_at, active_at, kind, project_id, host_id, archived, archived_at,
           archived_by_project, pinned, pin_order, memory_off)
           VALUES (?,?,?,?,'user',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (tid, user_id, public, title, chat["model"], messages, chat["context"], _json(chat["tools"]),
         chat["created_at"], chat["updated_at"], now, "project" if project else "chat",
         project["id"] if project else None, project["host_id"] if project else None,
         int(archived), now if archived else "", int(by_project), chat["pinned"], chat["pin_order"], chat["memory_off"]),
    )
    chat_tx.thread_event(conn, user_id, tid, transcript_changed=True)
    if project:
        return "project"
    return "detached" if chat["kind"] == "project" else "personal"


def import_chats(user_id: int, file) -> dict:
    expected = _signature(file, user_id)
    if not hmac.compare_digest(expected, file.read(_TAG_SIZE)):
        raise ChatValidationError("Choose an unmodified Fuse backup from this account and server.")
    counts = {"personal": 0, "project": 0, "detached": 0, "skipped": 0}
    with zipfile.ZipFile(file) as archive, chat_tx.transaction() as conn:
        manifest = json.loads(archive.read("manifest.json"))
        if manifest["format"] != _FORMAT:
            raise ChatValidationError("Unsupported chat backup version.")
        if manifest["unreadable"]:
            counts["unreadable"] = manifest["unreadable"]
        now = db.now()
        for index in range(manifest["chats"]):
            chat = json.loads(archive.read(f"chats/{index}.json"))
            counts[_restore_chat(conn, user_id, chat, now)] += 1
        if counts["project"]:
            hosts.projects_changed(conn, user_id)
    return counts
