"""Read-only, owner-scoped context for the private side of a voice call."""
from __future__ import annotations

import re

from . import chat_recall, chat_run_state, chat_schema, chat_snapshots, chat_views, db, hosts, secret_guard
from .chat_schema import ChatValidationError


def _project(conn, user_id, binding):
    kind = binding.get("kind", "chat")
    hid, pid = binding.get("host_id"), binding.get("project_id")
    if kind == "chat" and hid is None and pid is None:
        return None
    if kind != "project" or not all(
        type(i) is int and 0 < i <= db.SQLITE_INT_MAX
        or isinstance(i, str) and re.fullmatch(r"[1-9][0-9]{0,18}", i) and int(i) <= db.SQLITE_INT_MAX
        for i in (hid, pid)
    ):
        raise ChatValidationError("Invalid call project")
    project = hosts.resolve_project_id(user_id, int(pid), conn)
    if not project or project["host_id"] != int(hid):
        raise ChatValidationError("Project not found or machine disabled", 404)
    return project


def _clip(text, limit):
    """The start of a message and its end: an answer leads with one or closes on it."""
    return text if len(text) <= limit else text[:limit * 2 // 3] + " […] " + text[-(limit // 3):]


def _history(conn, user_id, row, masks):
    # Reuse recall's display projection, not its search index (a miss writes it).
    end = row["message_count"]
    if end is None:
        raise ChatValidationError(chat_schema.UNREADABLE_TRANSCRIPT, 409)
    if not end:
        return []
    start = max(0, end - 12)
    _, messages = chat_recall._projected_window(conn, user_id, row["id"], start, end, end - 1, "both",
                                               positions=range(start, end))
    history = []
    for message in messages:
        visible = chat_recall.project_message(message, "both", masks, row["message_id"])
        if visible:
            role, text = visible
            history.append({"role": role, "text": _clip(text, 1200)})
    return history[-8:]


def _worker(row, masks):
    try:
        message = chat_snapshots.message(row)
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError) as exc:
        raise ChatValidationError(chat_schema.UNREADABLE_TRANSCRIPT, 409) from exc
    if not isinstance(message, dict) or any(not isinstance(message.get(k) or [], list) for k in ("tools", "segments")):
        raise ChatValidationError(chat_schema.UNREADABLE_TRANSCRIPT, 409)
    activity = chat_views.with_activity({}, row).get("agent", {}).get("activity")
    current = chat_views.agent_current_activity(message, activity, row["status"])
    if current not in ("queued", "thinking", "writing", "waiting", "calling") and not chat_recall._known_tool_name(current):
        current = "working"
    worker = {"status": "stopping" if row["cancel_requested"] else row["status"],
              "activity": chat_recall.safe(masks, current)[:64],
              "latest_text": _clip(chat_recall.safe(masks, message.get("content")), 1200)}
    # Mask full labels before clipping. Never forward arguments, outputs or reasoning.
    for trace in reversed(message.get("tools") or []):
        if not isinstance(trace, dict) or trace.get("kind") == "not_run":
            continue
        name = trace.get("name")
        if name == "todo_write":
            if "tasks" not in worker and trace.get("status") == "done" and isinstance(trace.get("todos"), list):
                tasks = [{"status": t.get("status"), "content": chat_recall.safe(masks, t.get("content"))}
                         for t in trace["todos"] if isinstance(t, dict)]
                worker["tasks"] = chat_run_state._todo_progress(tasks)
        elif ("last_action" not in worker and not trace.get("parent") and isinstance(name, str)
              and chat_recall._known_tool_name(name)):
            worker["last_action"] = chat_recall.safe(masks, trace.get("description") or name)[:120]
        if "last_action" in worker and "tasks" in worker:
            break
    return worker


def snapshot(user_id: int, thread_id: str | None, binding: dict) -> dict:
    """Resolve the target afresh. Only `context` is intended for the model."""
    if thread_id is not None and (not isinstance(thread_id, str) or not chat_schema.PUBLIC_ID_RE.fullmatch(thread_id)):
        raise ChatValidationError("Invalid chat id")
    masks = secret_guard.map_for(user_id)  # May need its own pool checkout.
    if masks.broken:
        raise ChatValidationError("Secret protection unavailable", 503)
    row = None
    with db.tx() as conn:
        conn.execute("BEGIN")
        if thread_id is not None:
            row = conn.native(
                """SELECT t.id,t.public_id,t.kind,t.host_id,t.project_id,t.title,t.model,
                          JSON_LENGTH(t.messages) AS message_count,
                          r.id AS root_id,r.status,r.cancel_requested,r.message_id,r.message,r.message_delta,r.activity,
                          (SELECT COUNT(*) FROM chat_permission_asks a WHERE a.user_id=t.user_id AND a.thread_id=t.id
                           AND a.status='pending' AND a.expires_at>%s) AS approvals
                   FROM chat_threads t LEFT JOIN chat_runs r ON r.active_parent_thread=t.id AND r.user_id=t.user_id
                   WHERE t.user_id=%s AND t.public_id=%s""", (db.now(), user_id, thread_id)).fetchone()
            if not row:
                raise ChatValidationError("Chat not found", 404)
            binding = row
        if not isinstance(binding, dict):
            raise ChatValidationError("Invalid call target")
        project = _project(conn, user_id, binding)
        context = {"project": chat_recall.safe(masks, project["name"])[:100] if project else None,
                   "host": chat_recall.safe(masks, project["alias"])[:40] if project else None}
        waiting = False
        if row:
            pk = row["id"]
            waiting = bool(row["approvals"]) or secret_guard.waiting(user_id, pk)
            children = conn.execute(
                """SELECT status, CASE WHEN json_valid(request) THEN json_extract(request, '$.agent.description') END AS description
                   FROM chat_runs WHERE user_id=? AND thread_id=? AND parent_run_id IS NOT NULL
                   AND status IN ('queued','running') ORDER BY updated_at DESC, id DESC LIMIT 6""", (user_id, pk))
            context.update(
                title=chat_recall.safe(masks, row["title"])[:80],
                history=_history(conn, user_id, row, masks),
                worker=_worker(row, masks) if row["root_id"] else None,
                children=[{"status": child["status"], "task": chat_recall.safe(masks, child["description"])[:120]}
                          for child in children],
                pending_approvals=row["approvals"], waiting=waiting,
            )
    return {
        "pk": row["id"] if row else None, "thread_id": row["public_id"] if row else None,
        "root_id": row["root_id"] if row else None, "waiting": waiting,
        "kind": "project" if project else "chat", "host_id": project["host_id"] if project else None,
        "project_id": project["project_id"] if project else None,
        "model": row["model"] if row else project["default_model"] if project else "", "context": context,
    }
