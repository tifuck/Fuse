"""On-demand attention signals. Publishing a change never reads a chat."""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta, timezone

from . import chat_threads, chat_tx
from .push import _redact_secrets


def emit(uid: int) -> None:
    with chat_tx.transaction() as conn:
        chat_tx.event(conn, uid, "assistant.board", None, {"invalidated": True})


_BLOCKING = re.compile(r"\b(?:block(?:s|ed|ing)?|cannot proceed|can't proceed|waiting for you|approval|"
                       r"delete|drop|destroy|overwrite|wipe|irreversible|production|deploy|rollback)\b", re.I)
_IMPORTANT = re.compile(r"\b(?:security|access|permission|secret|password|credential|token|billing|charge|"
                        r"cost|pay|budget|deadline|publish|release|migrate|migration)\b|\$\d", re.I)


def prioritize(board: dict, settings: dict) -> dict:
    """Highlights only; keep the user's full activity board intact."""
    level = settings.get("involvement", "important")
    if level == "everything":
        return board

    def highlight(item):
        kind = item["kind"]
        if kind in ("ask", "held", "failed", "schedule", "proposal"):
            return True
        if kind == "question":
            question = " ".join([item.get("detail") or "", *(item.get("options") or [])])
            return _BLOCKING.search(question) or (level == "important" and _IMPORTANT.search(question))
        return level == "important" and kind in ("followup", "notice")

    return {"needs": [item for item in board["needs"] if highlight(item)], "moving": []}


# Only explicit unfinished work in the last reply, never the age of a chat,
# a model's suggested prompts, or a question the user may have dismissed.
_NEXT = re.compile(r"^(?:next(?: steps?)?|still to do|remaining(?: work)?|left to do|unfinished|(?:still )?pending|"
                   r"partially (?:done|completed?)|blocked(?: on)?|follow[- ]?up)\s*:\s*(.*)$", re.I)
_PARTIAL = re.compile(r"^(?:I (?:couldn't|could not|haven't yet|still need to|was unable to)|"
                      r"(?:I(?:'m| am) )?(?:still )?blocked (?:on|by)|partially (?:done|completed?)[.,;:])\s+\S", re.I)
_EMPTY = re.compile(r"^(?:none|nothing|n/a|done|no further (?:work|action|steps?))\b", re.I)


def _evidence(message: dict) -> str:
    from .chat_views import final_report_text

    tools = message.get("tools")
    for trace in reversed(tools) if isinstance(tools, list) else ():
        if not isinstance(trace, dict) or trace.get("parent") or trace.get("status") == "error" or trace.get("error"):
            continue
        if trace.get("name") == "ask_user" and trace.get("ends_turn"):
            return ""
        if trace.get("name") != "todo_write" or not isinstance(trace.get("todos"), list):
            continue
        todo = [t for t in trace["todos"] if isinstance(t, dict) and t.get("status") in ("in_progress", "pending")
                and isinstance(t.get("content"), str) and t["content"].strip()]
        if todo:
            first = next((t for t in todo if t["status"] == "in_progress"), todo[0])
            return f"{len(todo)} open task{'s' if len(todo) != 1 else ''}: {first['content']}"
        break  # A settled or cleared list supersedes every earlier one.

    heading = False
    fenced = False
    for raw in final_report_text(message).splitlines():
        if raw.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
            continue
        if fenced or not raw.strip() or raw.startswith("    "):
            continue
        line = raw.strip().lstrip("#-* ").replace("**", "")
        match = _NEXT.match(line)
        if (match and not match[1]) or line.lower() in ("next steps", "remaining work"):
            heading = True
            continue
        if heading or match or line.startswith("[ ] "):
            text = (match[1] if match else line).removeprefix("[ ] ").strip()
            if text and not _EMPTY.match(text) and not text.endswith("?"):
                return line if match else "Next step: " + text
        elif _PARTIAL.match(line):
            return line
        heading = False
    return ""


# Cache positive and negative results, not messages. On a cold read, inspect
# at most 16 latest root replies (not requests or thread transcripts). A new
# turn or edit changes the thread revision, so no stale answer survives it.
_CANDIDATES = 16
_REPLY_LIMIT = 128 * 1024
_cache: dict[tuple, str] = {}
_lock = threading.Lock()


def _details(conn, uid, keys):
    with _lock:
        details = {tid: _cache[key] for tid, key in keys.items() if key in _cache}
    missing = keys.keys() - details.keys()
    if not missing:
        return details
    # The matching end timestamp rules out a later transcript edit.
    rows = conn.execute(
        f"""SELECT t.id, SUBSTRING(r.message, 1, {_REPLY_LIMIT + 1}) AS reply
            FROM chat_threads t JOIN chat_runs r ON r.id=(
                SELECT n.id FROM chat_runs n WHERE n.thread_id=t.id AND n.user_id=t.user_id
                  AND n.parent_run_id IS NULL ORDER BY n.created_at DESC, n.updated_at DESC LIMIT 1)
            WHERE t.user_id=? AND t.id IN ({','.join('?' * len(missing))}) AND r.status='completed'
              AND r.user_id=t.user_id AND r.thread_id=t.id AND r.updated_at=t.updated_at""", (uid, *missing)).fetchall()
    for row in rows:
        raw = row["reply"] or ""
        if len(raw) > _REPLY_LIMIT:
            continue
        try:
            message = json.loads(raw)
        except (ValueError, RecursionError):
            continue
        if isinstance(message, dict):
            details[row["id"]] = _redact_secrets(_evidence(message))[:200]
    with _lock:
        for tid in missing:
            _cache[keys[tid]] = details.get(tid, "")
        while len(_cache) > 1024:
            _cache.pop(next(iter(_cache)))
    return details


def followups(conn, uid, settings, busy):
    from . import assistant_brain

    if not assistant_brain.reaches(assistant_brain.top_level(settings), "read"):
        return []
    cutoff = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = conn.execute(
        f"""SELECT t.id, t.project_id, t.revision, t.updated_at FROM chat_threads t
            WHERE t.user_id=? AND t.archived=0 AND {chat_threads.LISTED_SQL} AND t.schedule_id IS NULL
              AND t.updated_at<=? AND t.active_at<=? ORDER BY t.updated_at DESC LIMIT {_CANDIDATES}""",
        (uid, cutoff, cutoff)).fetchall()
    keys = {r["id"]: (uid, r["id"], r["revision"], r["updated_at"]) for r in rows if r["id"] not in busy
            and assistant_brain.reaches(assistant_brain.level_for(settings, r["project_id"]), "read")}
    details = _details(conn, uid, keys)
    return [{"thread_id": r["id"], "at": r["updated_at"], "detail": details[r["id"]]}
            for r in rows if details.get(r["id"])]
