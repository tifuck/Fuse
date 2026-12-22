"""On-demand attention signals. Publishing a change never reads a chat."""
from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timedelta, timezone

from . import chat_threads, chat_tx, db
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
# at most 16 latest root replies (not requests or whole transcripts). A new
# turn or edit changes the thread revision, so no stale answer survives it.
_CANDIDATES = 16
_REPLY_LIMIT = 128 * 1024
# finish_run stamps the run, then waits for the thread's lock to stamp the thread.
_FINISH_S = 60
_cache: dict[tuple, str] = {}
_lock = threading.Lock()


def _details(conn, uid, keys):
    with _lock:
        details = {tid: _cache[key] for tid, key in keys.items() if key in _cache}
    missing = keys.keys() - details.keys()
    if not missing:
        return details
    # Matching end timestamps rule out a later transcript edit. When they differ
    # by no more than one finish can take, read the reply from the transcript.
    rows = conn.native(
        f"""SELECT t.id, LEFT(CASE WHEN r.updated_at=t.updated_at THEN r.message ELSE (
                SELECT JSON_EXTRACT(l.messages, '$[last]') FROM chat_threads l
                WHERE l.id=t.id AND JSON_VALUE(l.messages, '$[last].id')=r.message_id) END, {_REPLY_LIMIT + 1}) AS reply
            FROM chat_threads t JOIN chat_runs r ON r.id=(
                SELECT n.id FROM chat_runs n WHERE n.thread_id=t.id AND n.user_id=t.user_id
                  AND n.parent_run_id IS NULL ORDER BY n.created_at DESC, n.updated_at DESC LIMIT 1)
            WHERE t.user_id=%s AND t.id IN ({','.join(['%s'] * len(missing))}) AND r.status='completed'
              AND r.user_id=t.user_id AND r.thread_id=t.id
              AND TIMESTAMPDIFF(SECOND, LEFT(r.updated_at,19), LEFT(t.updated_at,19)) BETWEEN 0 AND {_FINISH_S}""",
        (uid, *missing)).fetchall()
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


_SEARCH_PAGE = 16
_SEARCH_BYTES = 256 * 1024


def search_chats(uid, settings, args):
    """A page of readable chats, not a scan of every thread on the account."""
    from . import assistant_search, chat_questions, secret_guard

    hours, offset = args.get("hours", 72), args.get("offset", 0)
    query, project = args.get("query", ""), args.get("project")
    if set(args) - {"query", "hours", "offset", "project"}:
        raise ValueError("expected only query, hours, project or offset")
    if type(hours) is not int or not 1 <= hours <= 8760:
        raise ValueError("hours must be a whole number from 1 to 8760")
    if type(offset) is not int or not 0 <= offset <= db.SQLITE_INT_MAX - _SEARCH_PAGE:
        raise ValueError("use next_offset from the previous page")
    if not isinstance(query, str) or len(query) > 200 or len(query.split()) > 8:
        raise ValueError("query must be text of up to 8 words and 200 characters")
    words = chat_threads.search_words(query)
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
    scope, params = assistant_search.scope(settings, project)
    masks = secret_guard.map_for(uid)

    with db.tx() as conn:
        conn.execute("BEGIN")
        page = conn.execute(
            f"""SELECT t.id,t.public_id,t.title,t.project_id,t.updated_at,p.name AS project_name,
                       (SELECT r.message_id FROM chat_runs r WHERE r.active_parent_thread=t.id AND r.user_id=t.user_id) AS live,
                       q.question, a.ack
                FROM chat_threads t LEFT JOIN user_projects p ON p.id=t.project_id AND p.user_id=t.user_id
                LEFT JOIN chat_questions q ON q.thread_id=t.id AND q.user_id=t.user_id AND q.created_at>=?
                LEFT JOIN attention_acks a ON a.user_id=t.user_id AND (a.until IS NULL OR a.until>?)
                    AND a.ack=COALESCE(CONCAT('question:', t.id, '@', q.message_id), CONCAT('followup:', t.id, '@', t.updated_at))
                WHERE t.user_id=? AND t.archived=0 AND t.updated_at>=? AND {assistant_search.OWN_PROJECT} AND {scope}
                AND NOT EXISTS (
                    SELECT 1 FROM attention_acks d WHERE d.user_id=t.user_id AND d.ack=CONCAT('resolved:',t.id,'@',t.revision))
                ORDER BY t.updated_at DESC,t.id DESC LIMIT ? OFFSET ?""",
            ((datetime.now(timezone.utc) - timedelta(days=chat_questions.STALE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ"),
             db.now(), uid, cutoff, *params, _SEARCH_PAGE + 1, offset)).fetchall()
        rows = page[:_SEARCH_PAGE]
        if not rows:
            return {"scanned": 0, "matches": [], "next_offset": None, "limited": 0}
        # For a catch-up only read the last message. For keyword search, include
        # earlier messages if bounded. Never send raw JSON or tool output to JS.
        ids = [r["id"] for r in rows]
        payloads = conn.native(
            f"""SELECT id, LENGTH(messages) > {_SEARCH_BYTES} AS large,
                       CASE WHEN %s AND LENGTH(messages) <= {_SEARCH_BYTES} THEN messages
                            ELSE LEFT(JSON_EXTRACT(messages, '$[last]'), {_SEARCH_BYTES + 1}) END AS body
                FROM chat_threads WHERE user_id=%s AND id IN ({','.join('%s' for _ in ids)}) AND JSON_VALID(messages)""",
            (int(bool(words)), uid, *ids)).fetchall()
    bodies = {r["id"]: r for r in payloads}
    matches, limited = [], 0
    for row in rows:
        data = bodies.get(row["id"])
        raw = data["body"] if data else None
        if not data or (words and data["large"]) or (raw and len(raw) > _SEARCH_BYTES):
            limited += 1
        history = chat_threads._messages(raw) if raw and len(raw) <= _SEARCH_BYTES and raw.startswith("[") else []
        if raw and raw.startswith("{") and len(raw) <= _SEARCH_BYTES:
            history = [json.loads(raw)]
        messages = [{"role": item[0], "content": item[1]} for m in reversed(history)
                    if (item := assistant_search.project_message(m, "both", masks, row["live"]))]
        title = assistant_search.safe(masks, row["title"])
        project_name = assistant_search.safe(masks, row["project_name"])
        name = f"{title} {project_name}".lower()
        needed = {word for word in words if word not in name}
        found, snippet = chat_threads._scan_messages(messages, words, needed) if words else (set(), "")
        if found != needed:
            continue
        item = {"chat": row["public_id"], "title": title[:100], "updated_at": row["updated_at"],
                "running": bool(row["live"])}
        if row["project_id"]:
            item.update(project=str(row["project_id"]), project_name=project_name)
        if snippet:
            item["match"] = _redact_secrets(snippet)
        if messages:
            last = messages[0]
            text = chat_threads._snippet_text((last.get("content") or "")[-2048:])
            item["latest"] = {"role": last["role"], "text": _redact_secrets(text)[-400:]}
        # Catch-up can surface an open question or todo even in a tool-only
        # last turn. Never mistake an older answer for current evidence.
        last = history[-1] if history and isinstance(history[-1], dict) else {}
        if row["ack"] or (not row["question"] and chat_questions.question_of(last)):
            item["dismissed_or_deferred"] = True
        elif not item["running"] and last.get("role") == "assistant" and not last.get("error") and not last.get("stopped"):
            detail = assistant_search.safe(masks, row["question"] or _evidence(last))
            if detail:
                item["unfinished"] = detail[:200]
        matches.append(item)
    return {"scanned": len(rows), "matches": matches, "limited": limited,
            "next_offset": offset + len(rows) if len(page) > len(rows) else None}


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
