"""On-demand keyword lookup in ordinary display transcripts, not the attention queue."""
from __future__ import annotations

import re

from . import chat_schema, chat_threads, chat_tools, chat_views, db, secret_guard
from .push import _redact_secrets

ROLES = ("both", "user", "assistant", "tool")
_CHATS = 16
_HITS = 20
_SMALL = 256 * 1024
_WINDOW = 128
_LARGE_WINDOWS = 2
_WINDOW_CHARS = 1024 * 1024
_FROM_ASSISTANT = re.compile(r"From [^\r\n]{1,40}, your assistant:(?:\r?\n|$)")

# An orphaned project chat must not inherit standalone access.
OWN_PROJECT = "((t.kind='chat' AND t.project_id IS NULL) OR (t.kind='project' AND p.id IS NOT NULL))"
_THREADS = """FROM chat_threads t LEFT JOIN user_projects p ON p.user_id=t.user_id AND p.id=t.project_id
              LEFT JOIN chat_runs r ON r.active_parent_thread=t.id AND r.user_id=t.user_id"""


def scope(settings, project=None, *, need="read", column="t.project_id"):
    """Apply overrides before any limit, including the project directory's."""
    from . import assistant_brain, assistant_management

    allowed = assistant_brain.reaches(settings["level"], need)
    exceptions = [int(pid) for pid, level in settings.get("projects", {}).items()
                  if assistant_brain.reaches(level, need) != allowed]
    if not allowed and not exceptions:
        raise ValueError(f"this needs {need} access")
    if project is not None:
        if project == "standalone":
            return (f"{column} IS NULL" if allowed else "0=1"), []
        pid = assistant_management._id(project, "project")
        return (f"{column}=?", [pid]) if allowed != (pid in exceptions) else ("0=1", [])
    if not exceptions:
        return "1=1", []
    slots = ",".join("?" for _ in exceptions)
    return (f"({column} IS NULL OR {column} NOT IN ({slots}))" if allowed else f"{column} IN ({slots})"), exceptions


def safe(masks, text):
    if masks.broken or not isinstance(text, str) or not chat_schema._utf8_clean(text):
        return ""
    return _redact_secrets(secret_guard.mask_text(masks, text)).strip()


def _tools(message):
    from . import agent_catalog

    # Only fixed vocabulary. Unknown failed calls can have arbitrary names.
    labels = {}
    for call in message["tools"] if isinstance(message.get("tools"), list) else ():
        if not isinstance(call, dict) or not isinstance(name := call.get("name"), str):
            continue
        if (name not in agent_catalog.SCHEMAS and name not in chat_tools.SCHEMAS
                and name not in (*chat_tools.MEMORY_TOOL_IDS, "read_result", "ask_user")):
            continue
        status = call.get("status", "done")
        if status in ("running", "done", "error", "interrupted"):
            labels[f"{name} ({status})"] = None
    return ", ".join(labels)


def project_message(message, role, masks, live=None):
    """A single safe, searchable view shared with read_chat and recent catch-up."""
    if not isinstance(message, dict) or message.get("auto"):
        return None
    kind = message.get("role")
    text = message.get("content")
    if kind == "user" and role in ("user", "both") and isinstance(text, str):
        if _FROM_ASSISTANT.match(text):
            return None
    elif kind == "assistant" and role == "tool":
        kind, text = "tool", _tools(message)
    elif kind == "assistant" and role in ("assistant", "both") and isinstance(text, str):
        if message.get("stopped") or message.get("error") or (live and message.get("id") == live):
            return None
        text = chat_views.final_report_text(message)
    else:
        return None
    text = safe(masks, text)
    return (kind, text) if text else None


def _window(conn, uid, tid, start, end, focus, role):
    """Read [start, end) of a large chat. A huge neighbour never hides the focus row."""
    path = f"$[{start} to {end - 1}]"
    raw = conn.native("SELECT LEFT(JSON_EXTRACT(messages,%s),%s) FROM chat_threads WHERE user_id=%s AND id=%s",
                      (path, _WINDOW_CHARS + 1, uid, tid)).fetchone()[0]
    if raw and len(raw) <= _WINDOW_CHARS:
        rows = chat_threads._messages(raw)
        if len(rows) == end - start:
            return start, rows
    # Drop bulky fields on the server before retrying a single row. Never
    # parse a clipped JSON string as a message or lose the rest of the chat.
    drop = "'$.segments','$.content'" if role == "tool" else "'$.tools'"
    raw = conn.native(
        f"""SELECT LEFT(JSON_REMOVE(JSON_EXTRACT(messages,%s),'$.attachments','$.permissions','$.reasoning',{drop}),%s)
            FROM chat_threads WHERE user_id=%s AND id=%s""", (f"$[{focus}]", _WINDOW_CHARS + 1, uid, tid)).fetchone()[0]
    return focus, chat_threads._messages(f"[{raw}]") if raw and len(raw) <= _WINDOW_CHARS else []


def read(uid, settings, chat, role, around, count):
    """Number in the original transcript, but count only visible rows toward the requested context."""
    if (not isinstance(chat, str) or not chat.strip() or len(chat) > 64 or not chat_schema._utf8_clean(chat)
            or role not in ROLES):
        raise ValueError("use a chat's public id and a valid role")
    if around is not None and (not isinstance(around, str) or not around.strip() or len(around) > 200
                               or not chat_schema._utf8_clean(around)):
        raise ValueError("around must be a message_id from search_chats")
    where, params = scope(settings)
    masks = secret_guard.map_for(uid)
    if masks.broken:
        raise ValueError("secret protection unavailable")
    with db.tx() as conn:
        conn.execute("BEGIN")
        target = conn.execute(
            f"""SELECT t.id,t.public_id,t.title,r.message_id AS live {_THREADS}
                WHERE t.user_id=? AND t.public_id=? AND {OWN_PROJECT} AND {where}""",
            (uid, chat.strip(), *params)).fetchone()
        if not target:
            raise ValueError("no such readable chat")
        tid = target["id"]
        # JSON_SEARCH treats its argument as a LIKE pattern. Match an exact
        # id only, then verify it against the row in the same read snapshot.
        needle = chat_threads._like(around)[1:-1] if around else None
        info = conn.native("""SELECT JSON_LENGTH(messages) AS n,
                                     JSON_UNQUOTE(JSON_SEARCH(messages,'one',%s,NULL,'$[*].id')) AS path
                              FROM chat_threads WHERE user_id=%s AND id=%s""", (needle, uid, tid)).fetchone()
        total = min(int(info["n"] or 0), chat_schema.MSG_MAX)
        focus = total - 1
        if around is not None:
            match = re.fullmatch(r"\$\[([0-9]+)\]\.id", info["path"] or "")
            if not match or int(match[1]) >= total:
                raise ValueError("message not found")
            focus = int(match[1])
        end = min(total, max(_WINDOW, focus + _WINDOW // 2)) if around else total
        start = max(0, end - _WINDOW)
        rows = []
        if total:
            start, rows = _window(conn, uid, tid, start, end, focus, role)
    target["title"] = safe(masks, target["title"]) or "New chat"
    visible = [(i, *projected) for i, msg in enumerate(rows, start)
               if (projected := project_message(msg, role, masks, target["live"]))]
    if around is not None:
        index = next((i for i, row in enumerate(visible) if row[0] == focus), None)
        if index is None or rows[focus - start].get("id") != around:
            raise ValueError("message unavailable for this role or too large to read")
        first = max(0, min(index - count // 2, len(visible) - count))
        visible = visible[first:first + count]
    else:
        visible = visible[-count:]
    return target, visible, total, len(visible) < count and len(rows) < total


def _page(conn, uid, settings, args):
    where, params = scope(settings, args.get("project"))
    if not args.get("archived"):
        where += " AND t.archived=0"
    anchor, before = None, chat_schema.MSG_MAX
    if "cursor" in args:
        cursor = args["cursor"]
        if not isinstance(cursor, str) or len(cursor) > 100:
            raise ValueError("invalid cursor")
        stamp, _, anchor = cursor.partition("/")
        anchor, _, end = anchor.partition("/")
        if (not chat_schema._ENDED_AT.fullmatch(stamp) or not chat_schema.PUBLIC_ID_RE.fullmatch(anchor)
                or not re.fullmatch(r"[1-9][0-9]{0,3}", end) or int(end) > chat_schema.MSG_MAX):
            raise ValueError("invalid cursor")
        before = int(end)
        where += " AND (t.updated_at<? OR (t.updated_at=? AND t.public_id<=?))"
        params.extend((stamp, stamp, anchor))
    rows = conn.execute(
        f"""SELECT t.id,t.public_id,t.title,t.project_id,t.archived,t.updated_at,p.name AS project_name,r.message_id AS live
            {_THREADS} WHERE t.user_id=? AND {OWN_PROJECT} AND {where}
            ORDER BY t.updated_at DESC,t.public_id DESC LIMIT ?""", (uid, *params, _CHATS + 1)).fetchall()
    return rows, anchor, before


def search(uid, settings, args):
    """Newest chats and messages first. An empty page with a cursor isn't the end."""
    if not isinstance(args, dict) or set(args) - {"query", "role", "project", "archived", "cursor"}:
        raise ValueError("expected query and optional role, project, archived, cursor")
    query, role = args.get("query"), args.get("role", "both")
    if (not isinstance(query, str) or not query.strip() or len(query) > 200 or len(query.split()) > 8
            or not chat_schema._utf8_clean(query)):
        raise ValueError("query must contain 1 to 8 words and at most 200 characters")
    if role not in ROLES or type(args.get("archived", False)) is not bool or ("project" in args and args["project"] is None):
        raise ValueError("use a valid role, project id or standalone, and boolean archived")
    words = chat_threads.search_words(query)
    masks = secret_guard.map_for(uid)
    if masks.broken:
        raise ValueError("secret protection unavailable")
    matches = []
    result = {"matches": matches, "next_cursor": None, "limited": 0}
    with db.tx() as conn:
        conn.execute("BEGIN")
        page, anchor, before = _page(conn, uid, settings, args)
        if not page:
            return result
        ids = [r["id"] for r in page[:_CHATS]]
        # Apply LIMIT to metadata first, never to rows carrying the full blob.
        bodies = {r["id"]: r["body"] for r in conn.native(
            f"""SELECT id,CASE WHEN LENGTH(messages)<=%s THEN messages END AS body
                FROM chat_threads WHERE user_id=%s AND id IN ({','.join('%s' for _ in ids)})""", (_SMALL, uid, *ids)).fetchall()}
        large = 0
        for row in page:
            tid, chat = row["id"], row["public_id"]
            end = before if chat == anchor else chat_schema.MSG_MAX
            key = f"{row['updated_at']}/{chat}/"
            if tid not in bodies or len(matches) >= _HITS or large >= _LARGE_WINDOWS:
                result["next_cursor"] = key + str(end)
                break
            if bodies[tid] is None:
                large += 1
                info = conn.native("SELECT JSON_LENGTH(messages) AS n,LENGTH(messages) AS size "
                                   "FROM chat_threads WHERE user_id=%s AND id=%s", (uid, tid)).fetchone()
                if not info["n"]:
                    result["limited"] += 1
                    continue
                end = min(end, info["n"])
                # Size the window by mean row length so a chat full of big
                # tool calls usually fits without retrying one row at a time.
                width = min(_WINDOW, max(1, _WINDOW_CHARS * info["n"] // info["size"]))
                start, rows = _window(conn, uid, tid, max(0, end - width), end, end - 1, role)
                if not rows:
                    result["limited"] += 1
            else:
                rows = chat_threads._messages(bodies[tid])[:end]
                if not rows and bodies[tid].strip() != "[]":
                    result["limited"] += 1
                start = 0
            for index in reversed(range(len(rows))):
                if len(matches) == _HITS:
                    start += index + 1
                    break
                msg = rows[index]
                projected = project_message(msg, role, masks, row["live"])
                if not projected:
                    continue
                kind, text = projected
                lower = text.lower()
                if not all(word in lower for word in words):
                    continue
                mid = msg.get("id")
                if not isinstance(mid, str) or not mid.strip() or len(mid) > 200 or not chat_schema._utf8_clean(mid):
                    result["limited"] += 1
                    continue
                at = msg.get("endedAt")
                snippet = chat_threads._clip(text, lower.index(words[0]), words[0])
                matches.append({"chat": chat, "title": safe(masks, row["title"])[:100] or "New chat",
                                "project": str(row["project_id"]) if row["project_id"] else None,
                                "project_name": safe(masks, row["project_name"])[:100] or None,
                                "message_id": mid, "role": kind, "text": " ".join(snippet.split()),
                                "at": at if isinstance(at, str) and chat_schema._ENDED_AT.fullmatch(at) else None,
                                "archived": bool(row["archived"])})
            if start:
                result["next_cursor"] = key + str(start)
                break
    return result
