"""Thread, project and user-context database CRUD.

Extracted verbatim from app/chats.py (see chats-extract.py in the modularize
snapshot). chat_store is imported lazily inside the mutating entry points: the
deliberate chats<->chat_store lazy cycle must not become a module-top import.
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import threading
import time
from uuid import uuid4

from . import chat_images, db
from .chat_tx import _stored_request
from .chat_tools import AVAILABLE, CODE_MODES, DEFAULT_TOOLS
from .chat_schema import (
    CONTEXT_MAX,
    DEFAULT_INSTRUCTIONS,
    TITLE_MAX,
    ChatValidationError,
    _legacy_text,
    _text,
    clip_context,
    dump_messages,
    effective_instructions,
    new_public_id,
    UNREADABLE_TRANSCRIPT,
    parse_messages,
    parse_reasoning_effort,
    parse_thread_tools,
    stored_messages,
)
from .chat_titles import _clean_title
from .database_errors import is_lock_conflict
from .chat_generation import cache_watch
from .sources import pool_badge

logger = logging.getLogger(__name__)

# Any active run keeps a thread "running", subagents included: a background
# child can outlive the root turn that spawned it and the sidebar must keep
# its spinner until the last one settles. So does a live background command
# (the rows command_jobs.list_thread_jobs shows), which outlives every run.
_THREAD_RUNNING_SQL = (
    "(EXISTS (SELECT 1 FROM chat_runs r "
    "WHERE r.thread_id=t.id AND r.status IN ('queued','running')) "
    "OR EXISTS (SELECT 1 FROM command_jobs j "
    "WHERE j.thread_id=t.id AND j.background=1 AND j.status IN ('running','cancelling')))"
)
# Without "running": list_threads and /chat/sync fill it from
# running_thread_ids, one query per list instead of two dependent subqueries
# per row.
# The thread's own list columns; chat_tx.thread_event reads them under the row
# lock without the joins below, so it never locks a project, host or schedule.
_THREAD_ROW_COLS = (
    "t.id, t.public_id, t.title, t.model, t.archived, t.created_at, t.updated_at, t.revision, "
    "t.kind, t.host_id, t.project_id, t.schedule_id, t.bypass_permissions, t.auto_permissions, t.memory_off, "
    "t.pinned, t.pin_order, t.unread, t.archived_at"
)
_THREAD_LIST_BASE_COLS = (
    f"{_THREAD_ROW_COLS}, "
    "h.alias AS host_alias, p.name AS project_name, "
    "p.color AS project_color, p.logo_rev AS project_logo_rev, p.archived AS project_archived, "
    "s.name AS schedule_name"
)
_THREAD_LIST_COLS = f"{_THREAD_LIST_BASE_COLS}, {_THREAD_RUNNING_SQL} AS running"
# A run or job belongs to its thread's owner, so the user's active rows are
# exactly the ones the per-row EXISTS checks would find.
_THREAD_RUNNING_IDS_SQL = (
    "SELECT DISTINCT thread_id FROM chat_runs WHERE user_id=? AND status IN ('queued','running') "
    "UNION SELECT DISTINCT thread_id FROM command_jobs "
    "WHERE user_id=? AND background=1 AND status IN ('running','cancelling')"
)
# The assistant's thread (app/assistant.py) is reached by its id only: it is
# never listed, searched or counted with the chats.
ASSISTANT_KIND = "assistant"
LISTED_SQL = "t.kind<>'assistant'"
def _alloc_public_id(conn) -> str:
    for _ in range(12):
        token = new_public_id()
        if conn.execute("SELECT 1 AS ok FROM chat_threads WHERE public_id=?", (token,)).fetchone() is None:
            return token
    raise ChatValidationError("could not allocate a chat id", 500)
def ensure_thread_public_ids(conn) -> None:
    db._ensure_column(conn, "chat_threads", "public_id", "TEXT")
    missing = conn.execute(
        "SELECT id FROM chat_threads WHERE public_id IS NULL OR public_id=''"
    ).fetchall()
    if missing:
        taken = {
            str(row[0])
            for row in conn.execute(
                "SELECT public_id FROM chat_threads WHERE public_id IS NOT NULL AND public_id!=''"
            )
        }
        for row in missing:
            token = new_public_id()
            while token in taken:
                token = new_public_id()
            taken.add(token)
            conn.execute("UPDATE chat_threads SET public_id=? WHERE id=?", (token, row["id"]))
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS chat_threads_public_id ON chat_threads(public_id)")
def resolve_thread_pk(user_id: int, token, conn=None):
    if token is None or token is False:
        return None

    def one(sql, args):
        if conn is not None:
            return conn.execute(sql, args).fetchone()
        return db.fetchone(sql, args)

    if isinstance(token, bool):
        return None
    if isinstance(token, int):
        if token < 1:
            return None
        row = one("SELECT id FROM chat_threads WHERE user_id=? AND id=?", (user_id, token))
        return int(row["id"]) if row else None
    text = str(token).strip()
    if not text:
        return None
    row = one("SELECT id FROM chat_threads WHERE user_id=? AND public_id=?", (user_id, text))
    if row:
        return int(row["id"])
    if text.isdigit():
        try:
            n = int(text)
        except ValueError:
            return None
        if n < 1 or n > db.SQLITE_INT_MAX:
            return None
        row = one("SELECT id FROM chat_threads WHERE user_id=? AND id=?", (user_id, n))
        return int(row["id"]) if row else None
    return None
def public_id_for(thread_pk, conn=None):
    if thread_pk is None:
        return None

    def one(sql, args):
        if conn is not None:
            return conn.execute(sql, args).fetchone()
        return db.fetchone(sql, args)

    try:
        pk = int(thread_pk)
    except (TypeError, ValueError):
        return str(thread_pk) if thread_pk else None
    row = one("SELECT public_id FROM chat_threads WHERE id=?", (pk,))
    if row and row["public_id"]:
        return str(row["public_id"])
    return None
def _norm_remote_path(path: str) -> str:
    text = (path or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    if len(text) > 1:
        text = text.rstrip("/")
    return text
# Writes only: reading a folder must not rebind the chat (and narrow its
# working root) to that folder.
_FILE_PROMOTE_TOOLS = frozenset({"write_file", "search_replace"})
def _generic_remote_root(root: str) -> bool:
    text = _norm_remote_path(root)
    return text in ("", "/", "~", ".", "~/")
def _temp_root(root: str) -> bool:
    """Temp is always in scope and never a project: binding a chat to /tmp
    would drop home/project access for the rest of the session."""
    from .permissions import is_temp_path

    text = _norm_remote_path(root)
    return is_temp_path(text, False) or is_temp_path(text, True)
def _session_root(cwd: str = "", path: str = "", *, tool: str = "") -> str:
    if cwd:
        return _norm_remote_path(cwd)
    text = _norm_remote_path(path)
    if not text:
        return ""
    if tool in ("read_file", "write_file", "search_replace"):
        return (text.rsplit("/", 1)[0] or "/") if "/" in text else "."
    return text
def get_user_context(user_id: int) -> dict:
    row = db.fetchone("SELECT chat_instructions,chat_profile,chat_context_revision,chat_recaps,chat_suggestions,chat_artifacts,chat_memory,chat_pick_model,chat_code_mode,chat_compact_at FROM users WHERE id=?", (user_id,))
    return _context_view(row)
def _context_view(row):
    from . import context_compact as ctxmod

    stored = (row["chat_instructions"] or "") if row else ""
    return {
        "instructions": effective_instructions(stored),
        "profile": _legacy_text(row["chat_profile"], CONTEXT_MAX) if row else "",
        "available": AVAILABLE,
        "default_instructions": DEFAULT_INSTRUCTIONS,
        "revision": row["chat_context_revision"] if row else 0,
        "recaps": bool(row["chat_recaps"]) if row and "chat_recaps" in row.keys() else True,
        # Opt-in: suggested next messages after each turn (app/chat_recaps.py).
        "suggestions": bool(row["chat_suggestions"]) if row and "chat_suggestions" in row.keys() else False,
        "artifacts": bool(row["chat_artifacts"]) if row and "chat_artifacts" in row.keys() else True,
        # Opt-in: off until the account turns it on (app/memory.py).
        "memory": bool(row["chat_memory"]) if row and "chat_memory" in row.keys() else False,
        # Opt-in: new chats start with no model until one is picked (static/chat).
        "pick_model": bool(row["chat_pick_model"]) if row and "chat_pick_model" in row.keys() else False,
        # The code mode of every chat that has not picked its own (chat_tools.code_setting).
        "code_mode": row["chat_code_mode"] if row and "chat_code_mode" in row.keys() and row["chat_code_mode"] in CODE_MODES else "only",
        # Every chat's auto-compact threshold in percent: 0 off, None the server's (context_compact.auto_compact).
        "compact_at": ctxmod.account_compact_at(row["chat_compact_at"]) if row else None,
    }
def set_user_context(user_id: int, *, instructions=None, profile=None, recaps=None, artifacts=None, memory=None,
                     pick_model=None, code_mode=None, suggestions=None, compact_at=..., strict: bool = False, expected_revision=None,
                     command_id=None) -> dict:
    """Save the given account switches. compact_at takes None (the server's default), so leaving it out is `...`."""
    from . import chat_checkpoint, chat_store as store, chat_tx, context_compact as ctxmod

    with store.transaction() as conn:
        fingerprint, previous = store.command(conn, user_id, command_id,
            ["context", instructions, profile, recaps, artifacts, expected_revision, *([memory] if memory is not None else []),
             *([["pick_model", pick_model]] if pick_model is not None else []),
             *([["code_mode", code_mode]] if code_mode is not None else []),
             *([["suggestions", suggestions]] if suggestions is not None else []),
             *([["compact_at", compact_at]] if compact_at is not ... else [])])
        if previous is not None:
            return previous
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if row is None:
            raise ChatValidationError("user not found", 404)
        store.check_revision(row["chat_context_revision"], expected_revision)
        _lock_revision(conn, "users", "chat_context_revision", row["chat_context_revision"], "id=?", (user_id,))
        stored_instructions = row["chat_instructions"] or ""
        stored_profile = row["chat_profile"] or ""
        if instructions is not None:
            stored_instructions = clip_context(instructions, strict=strict, field="instructions")
            if stored_instructions == DEFAULT_INSTRUCTIONS:
                stored_instructions = ""
        if profile is not None:
            stored_profile = clip_context(profile, strict=strict, field="profile")
        stored_recaps = 1 if (row["chat_recaps"] if "chat_recaps" in row.keys() else 1) else 0
        if recaps is not None:
            if not isinstance(recaps, bool):
                raise ChatValidationError("recaps must be true or false")
            stored_recaps = 1 if recaps else 0
        stored_artifacts = 1 if (row["chat_artifacts"] if "chat_artifacts" in row.keys() else 1) else 0
        if artifacts is not None:
            if not isinstance(artifacts, bool):
                raise ChatValidationError("artifacts must be true or false")
            stored_artifacts = 1 if artifacts else 0
        if memory is not None and not isinstance(memory, bool):
            raise ChatValidationError("memory must be true or false")
        if suggestions is not None and not isinstance(suggestions, bool):
            raise ChatValidationError("suggestions must be true or false")
        if pick_model is not None and not isinstance(pick_model, bool):
            raise ChatValidationError("pick_model must be true or false")
        if code_mode is not None and code_mode not in CODE_MODES:
            raise ChatValidationError("code_mode must be only, mixed or none")
        if compact_at is not ... and compact_at is not None and ctxmod.account_compact_at(compact_at) is None:
            raise ChatValidationError("compact_at must be 0, 50 to 95, or null")
        conn.execute(
            """UPDATE users SET chat_instructions=?,chat_profile=?,chat_recaps=?,chat_artifacts=?,
               chat_context_revision=chat_context_revision+1 WHERE id=?""",
            (stored_instructions, stored_profile, stored_recaps, stored_artifacts, user_id),
        )
        if memory is not None:
            conn.execute("UPDATE users SET chat_memory=? WHERE id=?", (1 if memory else 0, user_id))
        if pick_model is not None:
            conn.execute("UPDATE users SET chat_pick_model=? WHERE id=?", (1 if pick_model else 0, user_id))
        if code_mode is not None:
            conn.execute("UPDATE users SET chat_code_mode=? WHERE id=?", (code_mode, user_id))
        if suggestions is not None:
            conn.execute("UPDATE users SET chat_suggestions=? WHERE id=?", (1 if suggestions else 0, user_id))
        if compact_at is not ... and compact_at != row["chat_compact_at"]:
            conn.execute("UPDATE users SET chat_compact_at=? WHERE id=?", (compact_at, user_id))
            chat_tx.after_commit(lambda: chat_checkpoint.forget_auto_compact(user_id))
        if not stored_recaps and not (suggestions if suggestions is not None else row["chat_suggestions"]):
            from . import chat_recaps
            chat_recaps.disable(conn, user_id)
        result = _context_view(conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone())
        store.event(conn, user_id, "context.updated", payload=result)
        store.remember(conn, user_id, command_id, fingerprint, result)
        return result
# Context meter of a thread view, keyed by the exact stored values it is
# measured from. Rebuilding the replay re-reads and parses every run
# transcript the retained history does not cover: tens of milliseconds on a
# long thread, on every open. The TTL bounds a model window that moved with
# a catalog refresh.
_METER_TTL = 120.0
_METER_MAX = 256
_meters: dict[tuple, tuple[float, dict, bool]] = {}
_meters_lock = threading.Lock()
# The database the entries were measured against (thread ids are per schema).
_meters_pool = None


def _digest(value):
    return (len(value), hash(value)) if isinstance(value, (str, bytes)) else value


def _cached_meter(key):
    global _meters_pool
    pool = db.connect()
    with _meters_lock:
        if _meters_pool is not pool:
            _meters.clear()
            _meters_pool = pool
        hit = _meters.get(key)
        if hit is None:
            return None
        if time.monotonic() - hit[0] >= _METER_TTL:
            _meters.pop(key, None)
            return None
    return copy.deepcopy(hit[1]), hit[2]


def _store_meter(key, meter: dict, preamble: bool) -> None:
    entry = (time.monotonic(), copy.deepcopy(meter), preamble)
    pool = db.connect()
    with _meters_lock:
        if _meters_pool is not pool:
            return
        # One entry per thread: an older key for it can never match again.
        for old in [k for k in _meters if k[0] == key[0]]:
            _meters.pop(old, None)
        _meters[key] = entry
        while len(_meters) > _METER_MAX:
            _meters.pop(next(iter(_meters)))


def _view(row, *, include_messages: bool = False, coding: bool = False, conn=None, defer_meter=None, tail_size=0) -> dict:
    keys = row.keys() if hasattr(row, "keys") else []
    kind = row["kind"] if "kind" in keys and row["kind"] else "chat"
    if kind not in ("chat", "project", ASSISTANT_KIND):
        kind = "chat"
    public = ""
    if "public_id" in keys and row["public_id"]:
        public = str(row["public_id"])
    data = {
        "id": public or str(int(row["id"])),
        "title": _legacy_text(row["title"], TITLE_MAX) or "New chat",
        "model": _legacy_text(row["model"], 200),
        "archived": bool(row["archived"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "revision": int(row["revision"]),
        "kind": kind,
        "host_id": int(row["host_id"]) if "host_id" in keys and row["host_id"] is not None else None,
        "project_id": int(row["project_id"]) if "project_id" in keys and row["project_id"] is not None else None,
        "host_alias": row["host_alias"] if "host_alias" in keys else None,
        "project_name": row["project_name"] if "project_name" in keys else None,
        "running": bool(row["running"]) if "running" in keys else False,
        "archived_at": (row["archived_at"] or "") if "archived_at" in keys else "",
        "schedule_id": int(row["schedule_id"]) if "schedule_id" in keys and row["schedule_id"] is not None else None,
        "schedule_name": _legacy_text(row["schedule_name"], TITLE_MAX) if "schedule_name" in keys and row["schedule_name"] else "",
        "bypass_permissions": bool(row["bypass_permissions"]) if "bypass_permissions" in keys else False,
        "auto_permissions": bool(row["auto_permissions"]) if "auto_permissions" in keys else False,
        "memory_off": bool(row["memory_off"]) if "memory_off" in keys else False,
        "pinned": bool(row["pinned"]) if "pinned" in keys else False,
        "pin_order": int(row["pin_order"]) if "pin_order" in keys and row["pin_order"] is not None else 0,
        "unread": bool(row["unread"]) if "unread" in keys else False,
    }
    if kind == "project" and data["project_id"] is not None and "project_name" in keys and row["project_name"] is not None:
        from . import hosts

        data["project_color"] = hosts.project_color(data["project_id"], row["project_color"] if "project_color" in keys else "")
        data["project_logo_url"] = hosts.logo_url(data["project_id"], row["project_logo_rev"] if "project_logo_rev" in keys else 0)
        data["project_archived"] = bool(row["project_archived"]) if "project_archived" in keys and row["project_archived"] else False
    if include_messages:
        data["messages"] = parse_messages(row["messages"])
        from . import context_compact as ctxmod, context_meter

        raw_comp = row["compaction"] if "compaction" in keys else "{}"
        state = ctxmod.parse_state(raw_comp)
        model = data.get("model") or ""
        stored = state.get("meter") if isinstance(state.get("meter"), dict) else {}
        type_id = context_meter.source_type_for_model(model, stored)
        retained = row["retained_history"] if "retained_history" in keys else None if "retained_digest" in keys else "{}"
        retained_key = row["retained_digest"] if "retained_digest" in keys else _digest(retained)
        meter_key = (row["id"], row["user_id"], model, _digest(row["messages"]), _digest(raw_comp), retained_key)

        def measure(messages):
            # Measure the validated replay projection, including saved tool pairs,
            # rather than display previews or summed multi-request billing.
            from . import chat_history
            replay, history_info = chat_history.build(conn if conn is not None else db.connect(), row["user_id"], row["id"], messages, state,
                retained=retained, model=model)
            preamble = any(isinstance(msg, dict) and ctxmod.is_compact_preamble(str(msg.get("content") or "")) for msg in replay)
            rebuilt = context_meter.standing_meter(
                chat_history.for_model(replay, model), user_id=row["user_id"],
                model=model,
                type_id=type_id,
                override=state.get("window_override"),
                prior=stored if stored.get("model") == model else None,
            )
            # Preserve a source-resolved window only for generic model IDs whose
            # name cannot identify the backend (type_id None, e.g. a local Qwen
            # model). Named pools resolve to their real window every time.
            if (
                type_id is None
                and stored.get("model") == model
                and stored.get("limit")
                and not state.get("window_override")
            ):
                rebuilt.update(context_meter.meter(used=rebuilt["used"], limit=stored["limit"], model=model,
                                           estimated=True))
            meter = rebuilt
            meter["history_info"] = history_info
            _store_meter(meter_key, meter, preamble)
            return meter, preamble

        cached = _cached_meter(meter_key)
        if cached is not None:
            meter, preamble = cached
        elif defer_meter is not None and len(data["messages"]) > tail_size and not state.get("checkpoints"):
            # Settlement edits tool/card dictionaries in place. Replay must
            # measure their stored form, not the later display projection.
            source = [{**msg, **{k: [dict(t) for t in msg[k]] for k in ("tools", "permissions") if msg.get(k)}}
                      for msg in data["messages"]]
            defer_meter.append(lambda: measure(source)[0])
            meter, preamble = None, False
        else:
            meter, preamble = measure(data["messages"])
        _open_fields(data, row, state.copy(), meter, preamble, data["messages"])
    return data


def _open_fields(data, row, state, meter, preamble, messages) -> None:
    """What an open chat's view carries besides its messages: settings, the
    compaction state and the context meter the caller measured."""
    data["context"] = _legacy_text(row["context"], CONTEXT_MAX)
    data["tools"] = parse_thread_tools(row["tools"])
    if preamble:
        from .chat_views import compaction_cut
        data["context_cut"] = compaction_cut(messages, state)
    state["meter"] = meter
    model = data.get("model") or ""
    effort = state.get("effort") if isinstance(state.get("effort"), dict) else {}
    data["reasoning_effort"] = (effort.get("value") or "") if effort.get("model") == model else ""
    data["compaction"] = {
        "meter": meter,
        "strategy": state.get("strategy"),
        "auto": state.get("auto"),
        "warn_ratio": state.get("warn_ratio"),
        "auto_ratio": state.get("auto_ratio"),
        "keep_tail": state.get("keep_tail"),
        "window_override": state.get("window_override"),
        "auto_compact": state.get("auto_compact"),
        "auto_compact_at": state.get("auto_compact_at"),
        "cache": cache_watch.public(state.get("cache")),
        "pool": pool_badge.public(row["user_id"], state.get("pool")),
        "checkpoints": [
            {
                "id": cp.get("id"),
                "created_at": cp.get("created_at"),
                "strategy": cp.get("strategy"),
                "trigger": cp.get("trigger"),
                "tokens_before": cp.get("tokens_before"),
                "tokens_after": cp.get("tokens_after"),
            }
            for cp in (state.get("checkpoints") or [])
            if isinstance(cp, dict)
        ],
    }
def archived_counts(user_id: int, conn=None) -> dict:
    """How many archived chats and project sessions there are: the history's
    Archived button shows them without the archive list (GET
    /chat/threads?archived=1, loaded when the archive is opened)."""
    sql = f"SELECT COUNT(*) AS n, COALESCE(SUM(kind='project'),0) AS project FROM chat_threads t WHERE user_id=? AND archived=1 AND {LISTED_SQL}"
    row = conn.execute(sql, (user_id,)).fetchone() if conn is not None else db.fetchone(sql, (user_id,))
    return {"chat": int(row["n"]) - int(row["project"]), "project": int(row["project"])}
def waiting_thread_ids(user_id: int, conn=None) -> set[int]:
    """Threads with a permission card waiting for the user: the sidebar marks
    their rows. Asks a dead process left pending are cancelled at startup
    (permissions.recover)."""
    sql = "SELECT DISTINCT thread_id FROM chat_permission_asks WHERE user_id=? AND status='pending'"
    rows = conn.execute(sql, (user_id,)).fetchall() if conn is not None else db.fetchall(sql, (user_id,))
    return {int(r["thread_id"]) for r in rows}


def running_thread_ids(user_id: int, conn=None) -> set[int]:
    """Threads with an active run, subagents included, or a live background
    command: the sidebar's spinner (_THREAD_RUNNING_SQL per row)."""
    args = (user_id, user_id)
    rows = conn.execute(_THREAD_RUNNING_IDS_SQL, args).fetchall() if conn is not None else db.fetchall(_THREAD_RUNNING_IDS_SQL, args)
    return {int(r["thread_id"]) for r in rows if r["thread_id"] is not None}


def list_threads(user_id: int, *, archived: bool | None = False) -> list[dict]:
    if archived is None:
        rows = db.fetchall(
            f"""SELECT {_THREAD_LIST_BASE_COLS}
               FROM chat_threads t
               LEFT JOIN user_hosts h ON h.id=t.host_id
               LEFT JOIN user_projects p ON p.id=t.project_id
               LEFT JOIN chat_schedules s ON s.id=t.schedule_id
               WHERE t.user_id=? AND {LISTED_SQL} ORDER BY t.updated_at DESC, t.id DESC""",
            (user_id,),
        )
    else:
        rows = db.fetchall(
            f"""SELECT {_THREAD_LIST_BASE_COLS}
               FROM chat_threads t
               LEFT JOIN user_hosts h ON h.id=t.host_id
               LEFT JOIN user_projects p ON p.id=t.project_id
               LEFT JOIN chat_schedules s ON s.id=t.schedule_id
               WHERE t.user_id=? AND t.archived=? AND {LISTED_SQL} ORDER BY t.updated_at DESC, t.id DESC""",
            (user_id, 1 if archived else 0),
        )
    running = running_thread_ids(user_id) if rows else set()
    waiting = waiting_thread_ids(user_id) if rows else set()
    views = []
    for r in rows:
        view = _view(r)
        view["running"] = int(r["id"]) in running
        view["waiting"] = int(r["id"]) in waiting
        views.append(view)
    return views
# A search preview reads as prose: markdown syntax, table pipes, tags and ids
# would otherwise fill the few characters a sidebar row shows.
_SNIPPET_DROP = (
    (re.compile(r"(?m)^[ \t]*(?:```|~~~).*$"), " "),
    # No two blank runs side by side, and no [ inside a link's text: either made one long run of
    # spaces or brackets in a message cost its square on every search (100,000 spaces: over a minute).
    (re.compile(r"(?m)^[ \t]*(?:\|[ \t]*)?:?-{3,}:?[ \t]*(?:\|[ \t]*:?-{3,}:?[ \t]*)*(?:\|[ \t]*)?$"), " "),
    (re.compile(r"(?m)^[ \t]*(?:#{1,6}|>+|[-*+]|\d+[.)])[ \t]+"), ""),
    (re.compile(r"</?[A-Za-z][\w:-]*(?:\s[^<>]*)?/?>"), " "),
    # No ( in a link's target either: "[a](" repeated scanned to the end from every link (128 KB: 10 s).
    (re.compile(r"!?\[([^\]\[\n]*)\]\([^()\s]*\)"), r"\1"),
    (re.compile(r"\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b|\b[0-9a-f]{32}\b", re.I), " "),
    (re.compile(r"\|"), " "),
    (re.compile(r"[`*]+"), ""),
)
def _message_text(msg) -> str | None:
    """A message's content as the search preview reads it, or None for a
    message search never shows."""
    # Automated turns (background results handed back) are internal markup, not a preview.
    if not isinstance(msg, dict) or msg.get("auto"):
        return None
    return _snippet_text(msg.get("content") or "")
def _snippet_text(text: str) -> str:
    for pattern, repl in _SNIPPET_DROP:
        text = pattern.sub(repl, text)
    return " ".join(text.split())
# A message longer than this is cleaned only around where its raw text holds
# a word: cleaning a multi-MB message whole on every search holds the GIL.
_SNIPPET_WINDOW = 2048
def _message_pieces(msg, words: list[str]):
    """The cleaned text search reads in one message, in order: all of it, or
    for a long message a window around each raw hit."""
    if not isinstance(msg, dict) or msg.get("auto"):
        return
    raw = msg.get("content") or ""
    if len(raw) <= _SNIPPET_WINDOW:
        yield _snippet_text(raw)
        return
    lower = raw.lower()
    half = _SNIPPET_WINDOW // 2
    longest = max(map(len, words))
    # Each word's next hit, found again only once the windows pass it, so
    # every word's search moves forward through the message once.
    hits = {word: lower.find(word) for word in words}
    while True:
        idx = min((i for i in hits.values() if i >= 0), default=-1)
        if idx < 0:
            return
        end = idx + longest + half
        yield _snippet_text(raw[max(0, idx - half):end])
        pos = end - longest + 1
        for word, i in hits.items():
            if 0 <= i < pos:
                hits[word] = lower.find(word, pos)
def _clip(text: str, idx: int, needle: str) -> str:
    # Cut at spaces so neither edge shows half a word.
    start = max(0, idx - 42)
    if start:
        start = text.find(" ", start, idx) + 1 or start
    end = idx + len(needle) + 64
    cut = text.rfind(" ", idx + len(needle), end + 1) if end < len(text) else -1
    if cut > 0:
        end = cut
    return ("…" if start else "") + text[start:end]
def _message_snippet(msg, needle: str) -> str | None:
    text = _message_text(msg)
    idx = -1 if text is None else text.lower().find(needle)
    if idx < 0:
        return None
    return _clip(text, idx, needle)
def _messages(raw: str) -> list:
    try:
        msgs = json.loads(raw or "[]")
    except Exception:
        return []
    return msgs if isinstance(msgs, list) else []
def _snippet(raw: str, needle: str) -> str:
    for msg in _messages(raw):
        found = _message_snippet(msg, needle)
        if found is not None:
            return found
    return ""
# Search reads this many characters of each hit's transcript; the words it
# looks for are almost always in an early message, so the multi-MB rest is
# fetched only for the hits whose head does not settle them.
_SNIPPET_HEAD = 65536
def _head_messages(head: str):
    """The complete messages at the start of a transcript's first
    _SNIPPET_HEAD characters, in order."""
    decoder = json.JSONDecoder()
    skip = json.decoder.WHITESPACE.match
    pos = skip(head, 0).end()
    if not head.startswith("[", pos):
        return
    pos = skip(head, pos + 1).end()
    while True:
        try:
            msg, pos = decoder.raw_decode(head, pos)
        except ValueError:
            return
        yield msg
        pos = skip(head, pos).end()
        if not head.startswith(",", pos):
            return
        pos = skip(head, pos + 1).end()
def _scan_messages(msgs, words: list[str], needed: set[str]) -> tuple[set[str], str]:
    """(the needed words some message shows, a preview around the first
    message that shows one of the words: a needed one when there are any)."""
    found: set[str] = set()
    snippet = ""
    look = [w for w in words if w in needed] or words
    for msg in msgs:
        for text in _message_pieces(msg, words):
            if not text:
                continue
            lower = text.lower()
            found.update(w for w in needed if w in lower)
            if not snippet:
                for word in look:
                    idx = lower.find(word)
                    if idx >= 0:
                        snippet = _clip(text, idx, word)
                        break
            if snippet and found == needed:
                return found, snippet
    return found, snippet
# Transcript search cannot use an index, so it only scans the newest window
# of threads. Title, project and host matches stay unbounded (small columns).
# ponytail: real transcript search needs a FTS column (schema change); widen
# the window if users miss older hits before then.
_SEARCH_MESSAGE_WINDOW = 500
# shortcut: the window also stops at 32 MB of transcripts per list (the newest
# thread is always in), so a few huge chats cannot make every keystroke
# lowercase hundreds of MB; older hits past it need a real search index.
_SEARCH_MESSAGE_BYTES = 32 * 1024 * 1024
# Words past this many are ignored: each one adds a pass over the transcripts.
_SEARCH_WORDS = 8
_SEARCH_LIMIT = 50
def search_words(q: str) -> list[str]:
    """The query's distinct words, lowercased. A hit matches every one, in any
    order, each in its title, project, host or messages."""
    return list(dict.fromkeys(str(q or "").lower().split()))[:_SEARCH_WORDS]
def _like(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
def search_threads(user_id: int, q: str, *, archived: bool = False) -> list[dict]:
    return search_thread_lists(user_id, q)[1 if archived else 0]
def search_thread_lists(user_id: int, q: str) -> tuple[list[dict], list[dict]]:
    """(active, archived) search hits, up to 50 each, from one pass over the
    transcripts: the ones with more words in their title, project or host
    first, then newest first."""
    words = search_words(q)
    if not words:
        return [], []
    meta = ("(LOWER(t.title) LIKE ? ESCAPE '\\' OR LOWER(IFNULL(p.name,'')) LIKE ? ESCAPE '\\'"
            " OR LOWER(IFNULL(h.alias,'')) LIKE ? ESCAPE '\\')")
    meta_args = [arg for word in words for arg in (_like(word),) * 3]
    score = " + ".join(f"CASE WHEN {meta} THEN 1 ELSE 0 END" for _ in words)
    # Only what a message says counts, never its tool calls, results or
    # bookkeeping: a raw LIKE over the stored JSON matched "search" in every
    # chat that ever called web_search. Transcripts are stored with
    # ensure_ascii, so LOWER() folds only ASCII and non-ASCII letters come
    # back from JSON_SEARCH as stored.
    # shortcut: non-ASCII matches only lowercased or capitalized; full case
    # folding needs an unescaped search column (schema change).
    variants = [list(dict.fromkeys((word, word.capitalize()))) for word in words]
    content = [
        "(win.id IS NOT NULL AND ("
        + " OR ".join("JSON_SEARCH(LOWER(t.messages), 'one', ?, NULL, '$[*].content') IS NOT NULL" for _ in forms)
        + "))"
        for forms in variants
    ]
    where = " AND ".join(f"({meta} OR {body})" for body in content)
    where_args = [arg for word, forms in zip(words, variants) for arg in ((_like(word),) * 3 + tuple(_like(f) for f in forms))]
    # Rank once, then page the transcript reads. Only the message window
    # can contribute hidden hits; all-metadata hits already rank first.
    candidates = db.fetchall(
        f"""SELECT id, archived FROM (
                SELECT m.id, m.archived, ROW_NUMBER() OVER (
                    PARTITION BY m.archived ORDER BY m.score DESC, m.updated_at DESC, m.id DESC) AS n
                FROM (SELECT t.id, t.archived, t.updated_at, {score} AS score
                    FROM chat_threads t
                    LEFT JOIN user_hosts h ON h.id=t.host_id
                    LEFT JOIN user_projects p ON p.id=t.project_id
                    LEFT JOIN (SELECT id FROM (
                            SELECT c.id, SUM(LENGTH(c.messages)) OVER (
                                PARTITION BY c.archived ORDER BY c.updated_at DESC, c.id DESC ROWS UNBOUNDED PRECEDING
                            ) - LENGTH(c.messages) AS before_bytes
                            FROM ((SELECT id FROM chat_threads WHERE user_id=? AND archived=0
                                   ORDER BY updated_at DESC, id DESC LIMIT ?)
                                  UNION ALL
                                  (SELECT id FROM chat_threads WHERE user_id=? AND archived=1
                                   ORDER BY updated_at DESC, id DESC LIMIT ?)) newest
                            JOIN chat_threads c ON c.id=newest.id) recent
                         WHERE before_bytes < ?) win ON win.id=t.id
                    WHERE t.user_id=? AND t.archived IN (0,1) AND {LISTED_SQL} AND {where}) m
                ) ranked
             WHERE n <= ? ORDER BY n""",
        (*meta_args, user_id, _SEARCH_MESSAGE_WINDOW, user_id, _SEARCH_MESSAGE_WINDOW, _SEARCH_MESSAGE_BYTES,
         user_id, *where_args, _SEARCH_MESSAGE_WINDOW + _SEARCH_LIMIT),
    )
    ranked = ([], [])
    for row in candidates:
        ranked[row["archived"]].append(row["id"])
    out = ([], [])
    waiting = waiting_thread_ids(user_id) if candidates else set()
    for offset in range(0, max(map(len, ranked)), _SEARCH_LIMIT):
        ids = [ident for hits, result in zip(ranked, out) if len(result) < _SEARCH_LIMIT
               for ident in hits[offset:offset + _SEARCH_LIMIT]]
        if not ids:
            break
        rows = db.fetchall(
            f"""SELECT {_THREAD_LIST_COLS}, SUBSTRING(t.messages, 1, {_SNIPPET_HEAD + 1}) AS messages_head
               FROM chat_threads t
               LEFT JOIN user_hosts h ON h.id=t.host_id
               LEFT JOIN user_projects p ON p.id=t.project_id
               LEFT JOIN chat_schedules s ON s.id=t.schedule_id
               WHERE t.user_id=? AND {LISTED_SQL} AND t.id IN ({','.join('?' for _ in ids)})""",
            (user_id, *ids),
        )
        by_id = {row["id"]: row for row in rows}
        snippets = _search_snippets(user_id, rows, words)
        for ident in ids:
            if ident not in snippets:
                continue
            row = by_id[ident]
            result = out[1 if row["archived"] else 0]
            if len(result) < _SEARCH_LIMIT:
                view = _view(row)
                view["waiting"] = ident in waiting
                view["snippet"] = snippets[ident]
                result.append(view)
    return out
def _search_snippets(user_id, rows, words):
    needed, snippets, rest = {}, {}, []
    for row in rows:
        shown = " ".join(str(row[key] or "") for key in ("title", "project_name", "host_alias")).lower()
        needed[row["id"]] = {w for w in words if w not in shown}
        head = row["messages_head"] or ""
        # A head no longer than _SNIPPET_HEAD is the whole transcript.
        whole = len(head) <= _SNIPPET_HEAD
        found, snippets[row["id"]] = _scan_messages(_messages(head) if whole else _head_messages(head), words, needed[row["id"]])
        if found != needed[row["id"]]:
            if whole:
                needed[row["id"]] = None
            else:
                rest.append(row["id"])
    if rest:
        for row in db.fetchall(f"SELECT id, messages FROM chat_threads WHERE user_id=? AND id IN ({','.join('?' for _ in rest)})",
                               (user_id, *rest)):
            found, snippets[row["id"]] = _scan_messages(_messages(row["messages"]), words, needed[row["id"]])
            if found != needed[row["id"]]:
                needed[row["id"]] = None
    # The words matched only an automated turn: nothing the row could show.
    return {ident: snippet for ident, snippet in snippets.items() if needed[ident] is not None}
def get_thread(user_id: int, thread_id, *, observed_cursor: int | None = None, observed_thread_cursor: int | None = None,
               queued=(), mark_read=False, tail_size=0, on_tail=None, window=0):
    """mark_read: the page is showing the thread, which clears its finished-run
    badge. That write comes first, so a full view built after it already covers
    its thread.updated and the page has nothing to fetch again for it."""
    from . import chat_checkpoint, chat_store

    # Before the transaction's first read; see state_cursor_snapshot.
    stamps = chat_checkpoint.state_cursor_snapshot(user_id)
    unchanged = None
    with db.tx() as conn:
        conn.execute("BEGIN")
        pk = resolve_thread_pk(user_id, thread_id, conn)
        if pk is None:
            return None
        unread = mark_read and bool(conn.execute("SELECT unread FROM chat_threads WHERE id=?", (pk,)).fetchone()["unread"])
        # Check inside the same read transaction as the snapshot. A revision
        # alone is insufficient: live progress advances the event cursor without
        # changing the thread revision. Resolve ownership even on a cache hit.
        # The per-thread watermark is the precise check: another thread's
        # subagents advance the user-global cursor constantly, which would
        # defeat the short-circuit for every reconcile while they stream.
        if observed_thread_cursor is not None:
            watermark = chat_store.thread_event_watermark(user_id, pk)
            if watermark is not None and int(observed_thread_cursor) == watermark:
                unchanged = {"unchanged": True, "event_cursor": watermark, "thread_cursor": watermark}
        if unchanged is None and observed_cursor is not None:
            high = conn.execute("SELECT cursor FROM chat_event_cursors WHERE user_id=?", (user_id,)).fetchone()
            cursor = int(high[0]) if high else 0
            if cursor == observed_cursor:
                unchanged = {"unchanged": True, "event_cursor": cursor}
        if unchanged is None and not unread:
            return chat_store.thread_view(conn, user_id, pk, queued=queued, stamps=stamps,
                                          tail_size=tail_size, on_tail=on_tail, window=window)
    # The page that saw a turn finish here reconciles, and that read is
    # answered unchanged: it still reads the badge. The read leaves the
    # thread's watermark alone, so other tabs' reads stay unchanged too.
    if unread:
        mark_thread_read(user_id, pk)
    return unchanged or get_thread(user_id, thread_id, queued=queued, tail_size=tail_size, on_tail=on_tail, window=window)
def create_thread(
    user_id: int,
    *,
    model: str = "",
    messages: list | None = None,
    title: str = "",
    context: str = "",
    tools=None,
    expected_revision=None,
    command_id=None,
    kind=None,
    host_id=None,
    project_id=None,
    schedule_id=None,
    bypass_permissions: bool | None = None,
    auto_permissions: bool | None = None,
    memory_off: bool | None = None,
    internal: bool = False,
) -> dict:
    """internal: a server-side caller, the only one that may make kind
    'assistant' (app/assistant.py, one per user). Never unarchives projects."""
    from . import chat_store as store
    from . import hosts

    messages = chat_images.restore_messages(user_id, messages)
    request = ["create", model, messages, title, context, tools, expected_revision, kind, host_id, project_id, schedule_id,
               bypass_permissions, auto_permissions, *([memory_off] if memory_off is not None else [])]
    msgs = parse_messages(messages or [], strict=True, auto_ids=set())
    title = _clean_title(_text(title, "title", TITLE_MAX), strict=True)
    model = _text(model, "model", 200)
    context = clip_context(context, strict=True)
    tool_json = json.dumps(parse_thread_tools(tools, strict=tools is not None), separators=(",", ":"))
    payload = json.dumps(msgs, ensure_ascii=False, separators=(",", ":"))
    ts = db.now()
    with store.transaction() as conn:
        fingerprint, previous = store.command(conn, user_id, command_id, request)
        if previous is not None:
            return previous
        store.check_revision(0, expected_revision)
        thread_kind = "chat"
        hid = None
        pid = None
        proj = None
        if kind == ASSISTANT_KIND and internal:
            thread_kind = ASSISTANT_KIND
        elif kind not in (None, "", "chat"):
            if kind != "project":
                raise ChatValidationError("kind must be chat or project")
            thread_kind = "project"
            try:
                hid = int(host_id)
                pid = int(project_id)
            except (TypeError, ValueError):
                raise ChatValidationError("project threads need host_id and project_id")
            proj = conn.execute(
                "SELECT p.id, p.name, p.host_id, p.default_model, p.default_permissions, p.archived FROM user_projects p JOIN user_hosts h ON h.id=p.host_id "
                "WHERE p.id=? AND p.user_id=? AND p.host_id=? AND h.user_id=?" + db.for_update(conn),
                (pid, user_id, hid, user_id),
            ).fetchone()
            if proj is None:
                raise ChatValidationError("project not found", 404)
            # A new session brings an archived project back, with the
            # sessions archived along with it, as Unarchive does.
            if int(proj["archived"] or 0):
                if internal:
                    raise ChatValidationError("project was archived; review the destination", 409)
                hosts.set_project_archived(conn, user_id, pid, False)
            if not model:
                try:
                    model = (proj["default_model"] or "") if "default_model" in proj.keys() else ""
                except (KeyError, IndexError, TypeError):
                    model = ""
                model = _text(model, "model", 200)
        # The mode the client showed on the unsent chat, else the default.
        if bypass_permissions or auto_permissions:
            perms = "bypass" if bypass_permissions else "auto"
        elif bypass_permissions is False or auto_permissions is False:
            perms = "ask"
        else:
            perms = hosts.new_thread_permissions(user_id, conn, proj)
        if perms == "auto":
            from . import jev

            if not jev.user_can_auto(user_id):
                perms = "ask"
        tid = conn.execute("INSERT INTO chat_thread_ids DEFAULT VALUES").lastrowid
        conn.execute("DELETE FROM chat_thread_ids WHERE id=?", (tid,))
        public = _alloc_public_id(conn)
        sid = None
        if schedule_id is not None:
            try:
                sid = int(schedule_id)
            except (TypeError, ValueError):
                sid = None
        conn.execute(
            """INSERT INTO chat_threads (id, user_id, title, model, archived, messages, context, tools,
               created_at, updated_at, active_at, kind, host_id, project_id, public_id, schedule_id,
               bypass_permissions, auto_permissions)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (tid, user_id, title, model, 0, payload, context, tool_json, ts, ts, ts, thread_kind, hid, pid, public, sid,
             int(perms == "bypass"), int(perms == "auto")),
        )
        if memory_off:
            conn.execute("UPDATE chat_threads SET memory_off=1 WHERE id=?", (tid,))
        if thread_kind == ASSISTANT_KIND:
            # Its title is the assistant's name: no generated title replaces it.
            conn.execute("UPDATE chat_threads SET title_state='user' WHERE id=?", (tid,))
        # Its project's session count and latest session changed.
        if proj is not None:
            hosts.projects_changed(conn, user_id)
        result = store.publish_thread_view(conn, user_id, tid)
        store.remember(conn, user_id, command_id, fingerprint, result)
        return result
def update_thread(
    user_id: int,
    thread_id,
    *,
    title: str | None = None,
    model: str | None = None,
    archived: bool | None = None,
    pinned: bool | None = None,
    messages: list | None = None,
    context: str | None = None,
    tools=None,
    expected_revision=None,
    command_id=None,
    bypass_permissions: bool | None = None,
    auto_permissions: bool | None = None,
    reasoning_effort: str | None = None,
    memory_off: bool | None = None,
    brief: bool = False,
    history=None,
    window=0,
) -> dict | None:
    """brief: the caller reads only the list row and the revision, so a save
    that sends a transcript answers like one that does not, without it."""
    from . import chat_store as store, chat_tx

    if auto_permissions:
        from . import jev

        if not jev.user_can_auto(user_id):
            raise ChatValidationError("auto-approve needs the local permission judge or an OpenRouter key on /sources", 409)

    if history is not None and (not isinstance(history, dict) or not command_id or expected_revision is None or messages is not None):
        raise ChatValidationError("Invalid history command")
    # Before the transaction: the bytes come from another connection.
    messages = chat_images.restore_messages(user_id, messages)
    with store.transaction() as conn:
        request = ["update", thread_id, title, model, archived, pinned, messages, context, tools, expected_revision, bypass_permissions, auto_permissions]
        if reasoning_effort is not None:
            request.append(reasoning_effort)
        if memory_off is not None:
            request.append(["memory_off", memory_off])
        if history is not None:
            request.append(["history", history])
        fingerprint, previous = store.command(conn, user_id, command_id, request)
        if previous is not None:
            if history is not None:
                pk = resolve_thread_pk(user_id, thread_id, conn)
                if pk is None:
                    return None
                view = store.thread_view(conn, user_id, pk, window=window)
                return {**view, "inverse": previous["inverse"] if view["revision"] == previous["revision"] else None}
            if messages is not None and not brief:
                return previous
            pk = resolve_thread_pk(user_id, thread_id, conn)
            return _saved_view(conn, user_id, pk) if pk is not None else None
        pk = resolve_thread_pk(user_id, thread_id, conn)
        if pk is None:
            return None
        # This thread's runs, then the thread row: the order every finalizer
        # locks them in (run, thread, cursor). thread_view below reads (on
        # MariaDB, locks) the runs, and waiting for a finishing run while
        # holding the thread deadlocks.
        conn.execute("SELECT id FROM chat_runs WHERE thread_id=?", (pk,)).fetchall()
        # The current row under its lock, read after any finalizer we waited
        # for committed: a snapshot from before the wait would be stale.
        row = chat_tx.lock_thread(conn, pk, user_id)
        if row is None:
            return None
        store.check_revision(row["revision"], expected_revision)
        # Only a root run writes the transcript; a background subagent that
        # outlived its turn may keep running. Runs whose rows this removes go
        # when the next turn starts (Undo, then Redo, keeps them).
        if (messages is not None or history is not None) and conn.execute(
            "SELECT 1 FROM chat_runs WHERE thread_id=? AND parent_run_id IS NULL AND status IN ('queued','running')", (pk,)
        ).fetchone():
            raise ChatValidationError("cannot replace messages during an active run", 409)
        stored = None
        if history is not None:
            from . import chat_scrollback

            stored, messages, inverse = chat_scrollback.change(conn, row, history)
        _update_thread(conn, row, title=title, model=model, archived=archived, pinned=pinned, messages=messages, context=context,
                       tools=tools, reasoning_effort=reasoning_effort, stored=stored)
        if memory_off is not None:
            conn.execute("UPDATE chat_threads SET memory_off=? WHERE id=?", (1 if memory_off else 0, pk))
        if bypass_permissions is not None and bool(bypass_permissions) != bool(row["bypass_permissions"] if "bypass_permissions" in row.keys() else 0):
            from . import permissions as permissions_mod

            permissions_mod.set_bypass(user_id, pk, bool(bypass_permissions), conn=conn)
        if auto_permissions is not None and bool(auto_permissions) != bool(row["auto_permissions"] if "auto_permissions" in row.keys() else 0):
            from . import permissions as permissions_mod

            permissions_mod.set_auto(user_id, pk, bool(auto_permissions), conn=conn)
        if history is not None:
            result = store.publish_thread_view(conn, user_id, pk, transcript_changed=True, window=window)
            result["inverse"] = inverse
            store.remember(conn, user_id, command_id, fingerprint, {"revision": result["revision"], "inverse": inverse})
        elif messages is not None and not brief:
            result = store.publish_thread_view(conn, user_id, pk)
            store.remember(conn, user_id, command_id, fingerprint, result)
        else:
            # A save that sent no transcript gets none back: the page keeps
            # the list row and settings, and a full view is megabytes.
            result = _saved_view(conn, user_id, pk)
            store.thread_event(conn, user_id, pk, labels_only=messages is None and all(value is None for value in (model, context, tools, reasoning_effort)))
            # The receipt remember() keeps for a full view, so a retry is
            # answered with the thread as it is now.
            store.remember(conn, user_id, command_id, fingerprint, {chat_tx._VIEW_RECEIPT: result["id"]})
    return result
def _sidebar_view(conn, user_id: int, pk: int):
    row = conn.execute(
        f"""SELECT {_THREAD_LIST_COLS}
           FROM chat_threads t
           LEFT JOIN user_hosts h ON h.id=t.host_id
           LEFT JOIN user_projects p ON p.id=t.project_id
           LEFT JOIN chat_schedules s ON s.id=t.schedule_id
           WHERE t.id=? AND t.user_id=?""",
        (pk, user_id),
    ).fetchone()
    return _view(row) if row else None
def _saved_view(conn, user_id: int, pk: int):
    """The thread without its transcript: the list row plus the settings and
    the root run a full view carries."""
    from . import context_compact as ctxmod

    row = conn.execute(
        f"""SELECT {_THREAD_LIST_COLS}, t.context, t.tools, t.compaction
           FROM chat_threads t
           LEFT JOIN user_hosts h ON h.id=t.host_id
           LEFT JOIN user_projects p ON p.id=t.project_id
           LEFT JOIN chat_schedules s ON s.id=t.schedule_id
           WHERE t.id=? AND t.user_id=?""",
        (pk, user_id),
    ).fetchone()
    if row is None:
        return None
    view = _view(row)
    view["context"] = _legacy_text(row["context"], CONTEXT_MAX)
    view["tools"] = parse_thread_tools(row["tools"])
    effort = ctxmod.parse_state(row["compaction"]).get("effort")
    effort = effort if isinstance(effort, dict) else {}
    view["reasoning_effort"] = (effort.get("value") or "") if effort.get("model") == (view["model"] or "") else ""
    # The run's request and message are megabytes; the list needs its state.
    run = conn.execute(
        """SELECT id, thread_id, message_id, status, created_at, updated_at, cancel_requested, resume_count
           FROM chat_runs WHERE thread_id=? AND user_id=? AND status IN ('queued','running')
           AND parent_run_id IS NULL""",
        (pk, user_id),
    ).fetchone()
    view["run"] = {**dict(run), "cancel_requested": bool(run["cancel_requested"])} if run else None
    return view
def set_pin_order(user_id: int, ids, *, command_id=None) -> dict:
    """Write the pinned section's order. `ids` is the full pinned list, top first."""
    from . import chat_store as store, chat_tx

    order = [str(item).strip() for item in (ids or []) if str(item).strip()]
    with store.transaction() as conn:
        fingerprint, previous = store.command(conn, user_id, command_id, ["pin_order", order])
        if previous is not None:
            return previous
        pks: list[int] = []
        for token in order:
            pk = resolve_thread_pk(user_id, token, conn)
            if pk is not None and pk not in pks:
                pks.append(pk)
        # Every row first, then the events: publishing takes the event cursor,
        # and writing the next row after it would take a thread row after the
        # cursor (finalizers hold their thread row and wait for the cursor).
        # Ascending ids so two reorders lock the rows in one order.
        for pk, index in sorted((pk, index) for index, pk in enumerate(pks)):
            if chat_tx.lock_thread_id(conn, pk, user_id) is None:
                # Deleted since it resolved: no row, event or list entry.
                pks.remove(pk)
                continue
            conn.execute(
                "UPDATE chat_threads SET pin_order=? WHERE id=? AND user_id=? AND pinned=1",
                (index, pk, user_id),
            )
        for pk in pks:
            store.thread_event(conn, user_id, pk)
        result = {"threads": [_sidebar_view(conn, user_id, pk) for pk in pks]}
        store.remember(conn, user_id, command_id, fingerprint, result)
        return result
_MARK_READ_ATTEMPTS = 3


def mark_thread_read(user_id: int, thread_id) -> bool:
    """Viewing a thread clears its finished-run badge. No revision bump: the
    flag is display metadata, and the thread event carries the new state."""
    from . import chat_store as store

    pk = resolve_thread_pk(user_id, thread_id)
    if pk is None:
        return False
    # This locks the thread row, then the event cursor. A finishing subagent
    # locks its run, the cursor, then the thread row; a root turn its run,
    # the thread row, then all the thread's runs. No order of thread, cursor
    # and runs here is safe against both, so MariaDB may pick this small
    # transaction as the deadlock victim (1213). It rolled back whole and is
    # idempotent: run it again once the finalizer has committed.
    for attempt in range(1, _MARK_READ_ATTEMPTS + 1):
        try:
            with store.transaction() as conn:
                row = conn.execute("SELECT unread FROM chat_threads WHERE id=? AND user_id=?", (pk, user_id)).fetchone()
                if row is None or not row["unread"]:
                    return False
                conn.execute("UPDATE chat_threads SET unread=0 WHERE id=? AND user_id=?", (pk, user_id))
                store.thread_event(conn, user_id, pk, watermark=False)
            from . import assistant_brain

            assistant_brain.board_changed(user_id)
            return True
        except Exception as exc:
            if attempt == _MARK_READ_ATTEMPTS or not is_lock_conflict(exc):
                raise
            logger.warning("Marking thread %s read hit lock contention; retrying (attempt %d)", pk, attempt)
def _restore_project(conn, user_id: int, project_id: int) -> bool:
    """Bring an archived project back with the sessions archived along with
    it, as Unarchive does. Call it holding the run and thread rows this
    transaction writes: the project is locked after them."""
    from . import hosts

    proj = conn.execute("SELECT archived FROM user_projects WHERE id=? AND user_id=?" + db.for_update(conn),
                        (project_id, user_id)).fetchone()
    if proj is None or not int(proj["archived"] or 0):
        return False
    hosts.set_project_archived(conn, user_id, project_id, False)
    return True


def unarchive_on_activity(conn, row, ts):
    """A new message or transcript edit brings an archived chat (and its project) back."""
    if not int(row["archived"] or 0):
        return
    conn.execute("UPDATE chat_threads SET archived=0, archived_at='', archived_by_project=0, active_at=? WHERE id=?", (ts, row["id"]))
    if (row["kind"] if "kind" in row.keys() else "") == "project" and row["project_id"] is not None:
        if _restore_project(conn, row["user_id"], row["project_id"]):
            from . import hosts

            hosts.projects_changed(conn, row["user_id"])
def _lock_revision(conn, table: str, column: str, seen, where: str, args: tuple) -> None:
    """Row-lock what was just read, at the revision it was read at. The plain
    SELECT before it does not lock on MariaDB (BEGIN IMMEDIATE is a no-op
    there), so two writers could both pass the revision check and the later
    one write back stale state; this makes the second one conflict."""
    cur = conn.execute(f"UPDATE {table} SET {column}={column} WHERE {where} AND {column}=?", (*args, seen))
    if not cur.rowcount:
        raise ChatValidationError("revision conflict; reload the latest state", 409)


def _held_rows(conn, row, stored: list[dict], incoming) -> dict:
    """Rows the server already holds for the ids a transcript save sends: the
    stored transcript, plus the display rows a finished run wrote for rows the
    save brings back (Redo after Undo)."""
    held = {msg["id"]: msg for msg in stored}
    missing = list(dict.fromkeys(
        item["id"] for item in incoming if isinstance(item, dict) and item.get("role") == "assistant"
        and isinstance(item.get("id"), str) and item["id"] not in held))
    if not missing:
        return held
    from . import chat_views

    for start in range(0, len(missing), 400):
        batch = missing[start:start + 400]
        runs = conn.execute(
            "SELECT message_id,message,request FROM chat_runs WHERE user_id=? AND thread_id=? AND parent_run_id IS NULL "
            "AND status NOT IN ('queued','running') AND message_id IN (" + ",".join("?" for _ in batch) + ")",
            (row["user_id"], row["id"], *batch),
        ).fetchall()
        for run in runs:
            try:
                request = json.loads(run["request"] or "{}")
                message = chat_views._message(json.loads(run["message"] or "{}"), run["message_id"])
            except (TypeError, ValueError):
                continue
            projected = chat_views.display_messages(request if isinstance(request, dict) else {}, message, run["message_id"])
            for mid, msg in projected.items():
                parsed = parse_messages([msg])
                if mid not in held and parsed:
                    held[mid] = parsed[0]
    return held


def _drop_lost_permissions(item):
    """A permission segment whose record the server no longer holds (a Redo
    after the Undo deleted the turn's run; the page never sends records)
    goes, rather than refusing the whole save."""
    if not isinstance(item, dict) or not isinstance(item.get("segments"), list):
        return item
    records = item.get("permissions") if isinstance(item.get("permissions"), list) else []
    ids = {perm.get("id") for perm in records if isinstance(perm, dict)}
    segments = [seg for seg in item["segments"]
                if not (isinstance(seg, dict) and seg.get("type") == "permission" and seg.get("id") not in ids)]
    return item if len(segments) == len(item["segments"]) else {**item, "segments": segments}


def _content_sha(text) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def _undone_auto_ids(row, incoming) -> set:
    """Ids of server-written auto rows an earlier save removed that come back
    with the same text: they keep the automatic turn's cap."""
    from . import context_compact as ctxmod

    state = ctxmod.parse_state(row["compaction"] if "compaction" in row.keys() else None)
    undone = {entry["id"]: entry["sha"] for entry in state["undone_auto"]}
    return {item["id"] for item in incoming
            if isinstance(item, dict) and item.get("auto") is True and isinstance(item.get("id"), str)
            and isinstance(item.get("content"), str) and undone.get(item["id"]) == _content_sha(item["content"])}


def _undone_auto(prior: list[dict], before: list[dict], after: list[dict]) -> list[dict]:
    from . import context_compact as ctxmod

    kept = {msg["id"] for msg in after}
    rows = [entry for entry in prior if entry["id"] not in kept]
    rows += [{"id": msg["id"], "sha": _content_sha(msg["content"])} for msg in before if msg.get("auto") and msg["id"] not in kept]
    return rows[-ctxmod.UNDONE_AUTO_MAX:]


def _rebase_saved_rows(conn, row, stored: list[dict], messages) -> list[dict]:
    """Parse a transcript save from the page, keeping server-owned state of the
    rows it already holds.

    The page re-serializes every row it shows. Its tool traces are a settled,
    clipped view (child summaries, folded results, dropped fields) and it never
    sends permission records, so writing them back rewrote every earlier row:
    the retained provider history no longer matched, the next turn rebuilt the
    conversation from display traces, and the provider cache missed from the
    first row. A save may delete rows and whole traces and change user text and
    attachments; traces the server holds keep the server's bytes.
    """
    incoming = messages
    auto_ids = {msg["id"] for msg in stored if msg.get("auto")}
    if isinstance(incoming, str):
        try:
            incoming = json.loads(incoming)
        except (TypeError, ValueError):
            return parse_messages(messages, strict=True, auto_ids=auto_ids)
    if not isinstance(incoming, list):
        return parse_messages(incoming, strict=True, auto_ids=auto_ids)
    auto_ids |= _undone_auto_ids(row, incoming)
    held = _held_rows(conn, row, stored, incoming)
    raw = []
    for item in incoming:
        server = held.get(item.get("id")) if isinstance(item, dict) and isinstance(item.get("id"), str) else None
        if server and server.get("role") == item.get("role") and "permissions" not in item and server.get("permissions"):
            # Before the strict parse: a permission segment must find its record.
            item = {**item, "permissions": json.loads(json.dumps(server["permissions"]))}
        raw.append(_drop_lost_permissions(item))
    msgs = parse_messages(raw, strict=True, auto_ids=auto_ids)
    for msg in msgs:
        server = held.get(msg["id"])
        if not server or server.get("role") != msg["role"] or not msg.get("tools"):
            continue
        by_id = {}
        for trace in server.get("tools") or []:
            if trace.get("id"):
                by_id.setdefault(trace["id"], trace)
        msg["tools"] = [json.loads(json.dumps(by_id.pop(trace["id"]))) if trace.get("id") in by_id else trace
                        for trace in msg["tools"]]
    return msgs


def _update_thread(conn, row, *, title, model, archived, pinned, messages, context, tools, reasoning_effort=None, stored=None):
    if not row:
        return None
    if archived is not None and not isinstance(archived, bool):
        raise ChatValidationError("archived must be true or false")
    if pinned is not None and not isinstance(pinned, bool):
        raise ChatValidationError("pinned must be true or false")
    if archived and row["kind"] == ASSISTANT_KIND:
        raise ChatValidationError("the assistant's thread cannot be archived", 409)
    new_title = _clean_title(_text(title, "title", TITLE_MAX), strict=True) if title is not None else row["title"]
    new_state = "user" if title is not None else (row["title_state"] if "title_state" in row.keys() else "")
    new_model = _text(model, "model", 200) if model is not None else row["model"]
    new_archived = 1 if archived else 0 if archived is not None else int(row["archived"] or 0)
    # A newly pinned thread lands at the top of the pinned section; unpinning
    # keeps the old order so a re-pin restores the row's place.
    was_pinned = int(row["pinned"] if "pinned" in row.keys() and row["pinned"] else 0)
    pin_bits = ""
    pin_args: list = []
    if pinned is not None and bool(pinned) != bool(was_pinned):
        if pinned:
            pin_bits = ", pinned=1, pin_order=(SELECT COALESCE(MIN(s.pin_order), 1) - 1 FROM chat_threads s WHERE s.user_id=? AND s.pinned=1)"
            pin_args = [row["user_id"]]
        else:
            pin_bits = ", pinned=0"
    edited = False
    if messages is not None:
        stored_msgs = stored if stored is not None else stored_messages(row["messages"])
        if stored_msgs is None:
            raise ChatValidationError(UNREADABLE_TRANSCRIPT, 409)
        # A history command already spliced canonical rows, not client previews.
        msgs = messages if stored is not None else _rebase_saved_rows(conn, row, stored_msgs, messages)
        payload = json.dumps(msgs, ensure_ascii=False, separators=(",", ":"))
        from . import chat_recaps
        changed = msgs != stored_msgs if stored is not None else dump_messages(msgs) != dump_messages(stored_msgs)
        if changed:
            from . import chat_questions

            chat_recaps.activity(conn, row["user_id"], row["id"])
            # An edited transcript no longer ends on the question it had.
            chat_questions.clear(conn, row["user_id"], row["id"])
            if row["kind"] == ASSISTANT_KIND:
                from . import assistant_memory

                assistant_memory.invalidate_edited(conn, row["user_id"], row["id"], stored_msgs, msgs)
            edited = True
    else:
        payload = row["messages"]
    if not new_title:
        new_title = "New chat"
    new_context = clip_context(context, strict=True) if context is not None else (row["context"] if "context" in row.keys() else "")
    if tools is not None:
        tool_json = json.dumps(parse_thread_tools(tools, strict=True), separators=(",", ":"))
    else:
        tool_json = row["tools"] if "tools" in row.keys() and row["tools"] is not None else json.dumps(DEFAULT_TOOLS)
    # A rename, pin or archive labels the chat; it is not activity, so the row
    # keeps its place and age in the list.
    now = db.now()
    labels_only = all(value is None for value in (model, messages, context, tools, reasoning_effort))
    ts = row["updated_at"] if labels_only else now
    compaction_json = None
    from . import context_compact as ctxmod

    state = ctxmod.parse_state(row["compaction"] if "compaction" in row.keys() else None)
    if reasoning_effort is not None:
        # The picker's effort is the chat's, like its model: the next turn (and
        # wakes, which reuse it) sends it, and every device shows it.
        effort = {"model": new_model or "", "value": parse_reasoning_effort(reasoning_effort, strict=True) or ""}
        if state.get("effort") != effort:
            state["effort"] = effort
            compaction_json = ctxmod.dump_state(state)
    if messages is not None:
        # Recompute the meter from the new transcript in the same transaction:
        # a second UPDATE would race concurrent compaction writes (e.g. a
        # prune from an in-flight run) and ship without a revision bump.
        from . import hosts, context_meter

        state = ctxmod.invalidate_edited_checkpoints(state, stored_msgs, msgs)
        state["undone_auto"] = _undone_auto(state.get("undone_auto") or [], stored_msgs, msgs)
        previous = state.get("meter") or {}
        from . import chat_history
        replay, _history_info = chat_history.build(conn, row["user_id"], row["id"], msgs, state, kind=row["kind"])
        state["meter"] = context_meter.standing_meter(
            chat_history.for_model(replay, new_model), model=new_model, user_id=row["user_id"],
            override=state.get("window_override") or (
                previous.get("limit")
                if context_meter.source_type_for_model(new_model) is None and previous.get("model") == new_model
                else None
            ), prior=previous,
        )
        compaction_json = ctxmod.dump_state(state)
    conn.execute(
        "UPDATE chat_threads SET title=?, title_state=?, model=?, archived=?, messages=?, context=?, tools=?, updated_at=?, revision=revision+1"
        + pin_bits
        + (", compaction=?" if compaction_json is not None else "")
        + " WHERE id=? AND user_id=?",
        ([new_title, new_state, new_model, new_archived, payload, new_context, tool_json, ts] + pin_args
         + ([compaction_json] if compaction_json is not None else []) + [row["id"], row["user_id"]]),
    )
    old_archived = int(row["archived"] or 0)
    if new_archived != old_archived:
        from . import chat_tx

        # The board lists open chats only (app/assistant.py board).
        chat_tx._board_changed(row["user_id"])
        if new_archived:
            conn.execute("UPDATE chat_threads SET archived_at=?, archived_by_project=0 WHERE id=?", (now, row["id"]))
        else:
            # Restoring counts as activity, so auto-archive does not take it straight back.
            conn.execute("UPDATE chat_threads SET archived_at='', archived_by_project=0, active_at=? WHERE id=?", (now, row["id"]))
            if (row["kind"] if "kind" in row.keys() else "") == "project" and row["project_id"] is not None:
                if _restore_project(conn, row["user_id"], row["project_id"]):
                    from . import hosts

                    hosts.projects_changed(conn, row["user_id"])
    elif messages is not None:
        conn.execute("UPDATE chat_threads SET active_at=? WHERE id=?", (ts, row["id"]))
        if edited and archived is None:
            unarchive_on_activity(conn, row, ts)
    if title is not None:
        conn.execute("UPDATE chat_threads SET title_job_token='',title_job_until='' WHERE id=?", (row["id"],))
    elif model is not None and new_model != row["model"] and not new_state:
        conn.execute("UPDATE chat_threads SET title_attempts=0,title_attempted_at='' WHERE id=?", (row["id"],))
    return msgs if messages is not None else None


def live_jobs(conn, user_id: int, ids) -> bool:
    """Current read: command jobs can outlive a run without changing the thread revision."""
    return bool(ids and conn.execute(
        f"SELECT 1 FROM command_jobs WHERE user_id=? AND thread_id IN ({','.join('?' * len(ids))})"
        " AND status IN ('queued','running','cancelling') LIMIT 1" + db.for_update(conn),
        (user_id, *ids),
    ).fetchone())


def forget_thread_images(conn, user_id: int, ids) -> None:
    """Collect the keys before the thread delete cascades, evict only after commit."""
    from . import chat_tx

    shas = [r["sha"] for r in conn.execute(
        f"SELECT sha FROM chat_images WHERE user_id=? AND thread_id IN ({','.join('?' * len(ids))})" + db.for_update(conn),
        (user_id, *ids),
    ).fetchall()]
    if shas:
        chat_tx.after_commit(lambda: chat_images.forget(user_id, shas))


def forget_thread_rows(conn, user_id: int, ids) -> None:
    """What no foreign key removes with these threads: their command jobs
    (output included), composer drafts and events. Call after the thread.deleted
    events: those take the event cursor, which start_turn locks before
    command_jobs rows. The delete's own events stay, as every client drops
    the chat on them; chat_tx.prune_events takes those a day later."""
    ids = [int(i) for i in ids]
    if not ids:
        return
    from . import chat_scrollback

    chat_scrollback.forget(user_id, set(ids))
    marks = ",".join("?" * len(ids))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='command_jobs'").fetchone():
        conn.execute(f"DELETE FROM command_jobs WHERE user_id=? AND thread_id IN ({marks})", (user_id, *ids))
    # Composer drafts are keyed by the public id, which the thread.deleted
    # events carry (the thread rows are gone by now).
    publics = [payload.get("id") for payload in (json.loads(row["payload"]) for row in conn.execute(
        f"SELECT payload FROM chat_events WHERE user_id=? AND type='thread.deleted' AND thread_id IN ({marks})",
        (user_id, *ids)).fetchall()) if isinstance(payload, dict) and isinstance(payload.get("id"), str)]
    if publics:
        conn.execute(f"DELETE FROM chat_drafts WHERE user_id=? AND draft_key IN ({','.join('?' * len(publics))})",
                     (user_id, *publics))
    # shortcut: scans this user's events (a day of them at most); index
    # chat_events.thread_id if deleting a chat gets slow.
    conn.execute(
        f"DELETE FROM chat_events WHERE user_id=? AND thread_id IN ({marks})"
        " AND type NOT IN ('thread.deleted','run.cancel_requested','agent.cancel_requested')",
        (user_id, *ids),
    )


def delete_thread(user_id: int, thread_id, *, expected_revision=None, command_id=None,
                  cancel_active: bool = True, archived_before: str = "", idle_before: str = "") -> bool:
    """Delete a thread and its runs. A stale ``expected_revision`` is a no-op
    (False), so background sweepers can skip a thread that moved under them
    instead of aborting. With ``cancel_active=False`` (retention sweeps) the
    deletion refuses live work and scheduled chats. Only the mandatory idle
    limit overrides a pin. Interactive callers still cancel and delete."""
    from . import chat_store as store

    with store.transaction() as conn:
        fingerprint, previous = store.command(conn, user_id, command_id, ["delete", thread_id, expected_revision])
        if previous is not None:
            return previous
        pk = resolve_thread_pk(user_id, thread_id, conn)
        if pk is None:
            return False
        # All of this thread's runs first, through the same index walk as
        # update_thread: locking only the active ones let a rename hold the
        # thread's other runs that the DELETE below needs (deadlock).
        runs = conn.execute("SELECT id, updated_at FROM chat_runs WHERE thread_id=?", (pk,)).fetchall()
        active = conn.execute("SELECT id, message_id, status, parent_run_id FROM chat_runs WHERE thread_id=? AND user_id=? AND status IN ('queued','running')", (pk, user_id)).fetchall()
        # Run, thread, then the event cursor, the order finalizers and thread writers use.
        row = conn.execute(
            "SELECT revision, public_id, kind, project_id, pinned, schedule_id, archived, archived_at,"
            " active_at, updated_at, created_at FROM chat_threads WHERE id=? AND user_id=?" + db.for_update(conn),
            (pk, user_id),
        ).fetchone()
        if row is None:
            return False
        if expected_revision is not None:
            if type(expected_revision) is not int or expected_revision < 0:
                raise ChatValidationError("expected_revision must be a non-negative integer")
            if expected_revision != int(row["revision"]):
                return False
        if not cancel_active:
            if active or row["kind"] == ASSISTANT_KIND or row["schedule_id"] is not None or live_jobs(conn, user_id, [pk]):
                return False
            if idle_before:
                last = max(row["active_at"] or row["updated_at"], row["created_at"], *(r["updated_at"] for r in runs))
                if not last or last >= idle_before:
                    return False
            else:
                since = row["archived_at"] or row["updated_at"]
                if row["pinned"] or (archived_before and (not row["archived"] or not since or since >= archived_before)):
                    return False
        public = row["public_id"] or public_id_for(pk, conn)
        for run in active:
            conn.execute("UPDATE chat_runs SET cancel_requested=1,updated_at=? WHERE id=?", (db.now(), run["id"]))
            kind = "agent.cancel_requested" if run["parent_run_id"] else "run.cancel_requested"
            store.event(conn, user_id, kind, pk, store._cancel_event_payload(run))
        forget_thread_images(conn, user_id, [pk])
        conn.execute("DELETE FROM chat_runs WHERE thread_id=? AND user_id=?", (pk, user_id))
        conn.execute("DELETE FROM chat_threads WHERE id=? AND user_id=?", (pk, user_id))
        store.event(conn, user_id, "thread.deleted", pk, {"revision": row["revision"] + 1, "id": public})
        if row["kind"] == "project" and row["project_id"] is not None:
            from . import hosts

            hosts.projects_changed(conn, user_id)
        forget_thread_rows(conn, user_id, [pk])
        store.remember(conn, user_id, command_id, fingerprint, True)
    # Wake live workers after the commit so they stop promptly instead of
    # burning provider quota until the next periodic poll notices the row is gone.
    from . import chat_runs
    from .vault import unpin_run

    # The delete has committed: each step below is best effort on its own, so
    # one failure never skips the rest (command_jobs.cancel_orphans retries
    # the job cancel) nor reports the delete as failed.
    for run in active:
        try:
            chat_runs.cancel(run["id"])
        except Exception:
            logger.exception("Failed to cancel run %s of deleted thread %s", run["id"], pk)
        try:
            # The row is gone, so finish_run can never unpin it; a stale pin
            # keeps the vault unlocked past its idle timeout.
            unpin_run(user_id, run["id"])
        except Exception:
            logger.exception("Failed to unpin run %s of deleted thread %s", run["id"], pk)
    try:
        from . import command_jobs

        command_jobs.cancel_thread(user_id, pk)
    except Exception:
        logger.exception("Failed to cancel command jobs for deleted thread %s", pk)
    return True


def delete_schedule_owned_thread(user_id: int, thread_id: int, *, keep_thread_id: int | None = None) -> bool:
    """Trim one completed schedule thread. Detaching a user's chat also frees a slot."""
    from . import chat_drafts, chat_store as store

    tid = int(thread_id)
    if keep_thread_id is not None and tid == int(keep_thread_id):
        return False
    with store.transaction() as conn:
        # Lock all runs before the thread, as in delete_thread. A background
        # subagent can outlive its root turn.
        runs = conn.execute("SELECT status FROM chat_runs WHERE thread_id=?", (tid,)).fetchall()
        if any(r["status"] in ("queued", "running") for r in runs):
            return False
        row = conn.execute(
            "SELECT schedule_id, public_id, kind, project_id, pinned, title_state, messages"
            " FROM chat_threads WHERE id=? AND user_id=?" + db.for_update(conn), (tid, user_id),
        ).fetchone()
        if row is None or row["schedule_id"] is None:
            return False
        public = row["public_id"] or tid
        # Schedule prompts and unattended wakes are automatic. A steer or
        # follow-up is not; an unreadable history is never safe to discard.
        messages = stored_messages(row["messages"])
        continued = messages is None or any(m["role"] == "user" and not m.get("auto") for m in messages)
        chat_drafts.lock_drafts(conn, user_id)
        if (continued or row["pinned"] or row["title_state"] == "user"
                or conn.execute("SELECT 1 FROM chat_drafts WHERE user_id=? AND draft_key=?" + db.for_update(conn),
                                (user_id, str(public))).fetchone()
                or conn.execute("SELECT 1 FROM chat_queue WHERE thread_id=? AND user_id=? LIMIT 1" + db.for_update(conn),
                                (tid, user_id)).fetchone()
                or live_jobs(conn, user_id, [tid])):
            conn.execute("UPDATE chat_threads SET schedule_id=NULL, revision=revision+1 WHERE id=?", (tid,))
            conn.execute("UPDATE chat_schedules SET thread_id=NULL WHERE id=? AND user_id=? AND thread_id=?",
                         (row["schedule_id"], user_id, tid))
            store.thread_event(conn, user_id, tid)
            return True
        forget_thread_images(conn, user_id, [tid])
        conn.execute("DELETE FROM chat_runs WHERE thread_id=? AND user_id=?", (tid, user_id))
        conn.execute("DELETE FROM chat_threads WHERE id=? AND user_id=? AND schedule_id IS NOT NULL", (tid, user_id))
        store.event(conn, user_id, "thread.deleted", tid, {"id": public})
        if row["kind"] == "project" and row["project_id"] is not None:
            from . import hosts

            hosts.projects_changed(conn, user_id)
        forget_thread_rows(conn, user_id, [tid])
    try:
        from . import command_jobs

        command_jobs.cancel_thread(user_id, tid)
    except Exception:
        logger.exception("Failed to cancel command jobs for deleted thread %s", tid)
    return True
# Run ids and message ids are UUIDs; command job ids are 12 hex digits. A
# fork rewrites every occurrence (traces, provider transcripts, "task_id: …"
# lines the model saw) so the copy never shares an id with its source.
_FORK_ID_EDGE = r"(?<![0-9A-Za-z-])(?:{alts})(?![0-9A-Za-z-])"
_FORK_UUID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.I)
_FORK_ID_TOKEN = re.compile(r"[0-9A-Za-z-]+")
def _fork_rewriter(id_map: dict):
    """An edge-bounded id made only of [0-9A-Za-z-] is exactly one maximal
    token, so match tokens generically and look them up: linear in the text
    however many ids there are. Ids with other characters (none in practice)
    keep an explicit alternative, tried first as their match is longer."""
    ids = [old for old in id_map if old]
    if not ids:
        return lambda text: text
    odd = [i for i in ids if not _FORK_ID_TOKEN.fullmatch(i)]
    alts = [re.escape(i) for i in sorted(odd, key=len, reverse=True)] + [_FORK_ID_TOKEN.pattern]
    pattern = re.compile(_FORK_ID_EDGE.format(alts="|".join(alts)))

    def rewrite(text):
        if not isinstance(text, str) or not text:
            return text
        return pattern.sub(lambda m: id_map.get(m.group(0), m.group(0)), text)

    return rewrite
def _fork_request(text, rewrite, old_pk: int, new_pk: int, child: bool, old_anchors, new_anchors, steer_ids):
    text = rewrite(text)
    try:
        req = json.loads(text)
    except (TypeError, ValueError):
        return text
    if not isinstance(req, dict):
        return text
    changed = False
    if req.get("thread_id") == old_pk:
        req["thread_id"] = new_pk
        changed = True
    # A changed prefix must still fail Continue's edit check in the copy.
    anchor = req.get("history_start_anchor")
    if isinstance(anchor, list) and anchor == old_anchors[:len(anchor)]:
        req["history_start_anchor"] = new_anchors[:len(anchor)]
        changed = True
    agent = req.get("agent")
    if isinstance(agent, dict) and steer_ids:
        # Command receipts belong to the source. New ids make Continue use
        # its validated retained-history fallback, as after receipt pruning.
        for group, key in (("display_parts", "steer_id"), ("pending_steers", "id")):
            for item in agent.get(group) or []:
                if isinstance(item, dict) and item.get(key) in steer_ids:
                    item[key] = steer_ids[item[key]]
                    changed = True
    if child and isinstance(agent, dict) and not agent.get("wake_sent"):
        # The source chat delivers a finished child's report; a wake in the
        # fork would hand the same report over again.
        agent["wake_sent"] = True
        changed = True
    return json.dumps(req, ensure_ascii=False, separators=(",", ":")) if changed else text
def _fork_retained(raw, rewrite, old_anchors, new_anchors) -> str:
    """Carry the provider-history cache over to the fork. Its anchors hash
    message ids, so re-anchor them to the new ids, but only when the cache
    was valid for the source; a stale cache is dropped and rebuilt on send."""
    try:
        memory = json.loads(rewrite(raw or "{}"))
        old_anchor = json.loads(raw or "{}").get("anchor") or []
    except (TypeError, ValueError, AttributeError):
        return "{}"
    if not isinstance(memory, dict) or not old_anchor:
        return "{}"
    if old_anchors[:len(old_anchor)] != old_anchor:
        return "{}"
    memory["anchor"] = new_anchors[:len(old_anchor)]
    return json.dumps(memory, ensure_ascii=False, separators=(",", ":"))
def _copyable_columns(conn, table: str, names) -> list:
    """Row columns minus MariaDB generated ones, which refuse explicit values."""
    native = getattr(conn, "native", None)
    if native is None:
        return list(names)
    generated = {r[0] for r in native(
        "SELECT column_name FROM information_schema.columns WHERE table_schema=DATABASE() AND table_name=%s AND extra LIKE %s",
        (table, "%GENERATED%"),
    ).fetchall()}
    return [name for name in names if name not in generated]
def _fork_title(title: str) -> str:
    base = _legacy_text(title, TITLE_MAX) or "New chat"
    suffix = " (fork)"
    return _clean_title(base[: TITLE_MAX - len(suffix)].rstrip() + suffix) or "Fork"
def fork_thread(user_id: int, thread_id, *, expected_revision=None, command_id=None) -> dict | None:
    """Copy a chat or project session with everything it references:
    messages, subagent runs (and their transcripts), command jobs, recaps,
    thread permission grants and artifact links. Every run, message and job
    id is new, so the fork and its source can run side by side."""
    from . import chat_history, chat_store as store, chat_tx, chat_views

    with store.transaction() as conn:
        fingerprint, previous = store.command(conn, user_id, command_id, ["fork", thread_id, expected_revision])
        if previous is not None:
            return previous
        pk = resolve_thread_pk(user_id, thread_id, conn)
        if pk is None:
            return None
        before = conn.execute("SELECT revision FROM chat_threads WHERE id=? AND user_id=?", (pk, user_id)).fetchone()
        if before is None:
            return None
        store.check_revision(before["revision"], expected_revision)
        # Finalizers lock run then thread. A turn can settle between the first
        # read and the locking run read; never pair its reply with a placeholder.
        columns = chat_views.RUN_COLUMNS + ", message_version, display_legs"
        runs = conn.execute(f"SELECT {columns}, provider_messages FROM chat_runs WHERE thread_id=? AND user_id=?"
                            " ORDER BY created_at, id" + db.for_update(conn), (pk, user_id)).fetchall()
        if any(run["status"] in ("queued", "running") for run in runs):
            raise ChatValidationError("Wait for the running turn and its subagents to finish, or stop them, before forking.", 409)
        src = conn.execute(
            "SELECT revision, title, model, messages, context, tools, kind, host_id, project_id, compaction, loaded_tools,"
            " retained_history, bypass_permissions, auto_permissions, recap_epoch, recap_start_id, memory_off"
            " FROM chat_threads WHERE id=? AND user_id=?" + db.for_update(conn), (pk, user_id),
        ).fetchone()
        if src is None:
            return None
        store.check_revision(src["revision"], before["revision"])
        has_jobs = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='command_jobs'").fetchone() is not None
        jobs = conn.execute("SELECT * FROM command_jobs WHERE user_id=? AND thread_id=?" + db.for_update(conn),
                            (user_id, pk)).fetchall() if has_jobs else []
        if any(job["status"] in ("queued", "running", "cancelling") for job in jobs):
            raise ChatValidationError("A background command in this chat is still running. Wait for it or stop it before forking.", 409)
        messages = parse_messages(src["messages"])
        id_map: dict[str, str] = {}
        steer_ids = {}
        for msg in messages:
            if _FORK_UUID.fullmatch(str(msg.get("id") or "")):
                id_map[str(msg["id"])] = str(uuid4())
        for run in runs:
            if '"steer_id"' in run["request"]:
                agent = (_stored_request(run["request"]) or {}).get("agent") or {}
                for part in agent.get("display_parts") or []:
                    steer = part.get("steer_id")
                    if steer:
                        # A command id can be an ordinary word: only rewrite
                        # framed markers in the provider's transcript.
                        steer_ids[steer] = str(uuid4())
                        id_map[f"(steer:{chat_tx._json_needle(steer)})"] = f"(steer:{steer_ids[steer]})"
            id_map[str(run["id"])] = str(uuid4())
            if _FORK_UUID.fullmatch(str(run["message_id"] or "")) and str(run["message_id"]) not in id_map:
                id_map[str(run["message_id"])] = str(uuid4())
        for job in jobs:
            id_map[str(job["id"])] = uuid4().hex[:12]
        rewrite = _fork_rewriter(id_map)

        ts = db.now()
        tid = conn.execute("INSERT INTO chat_thread_ids DEFAULT VALUES").lastrowid
        conn.execute("DELETE FROM chat_thread_ids WHERE id=?", (tid,))
        public = _alloc_public_id(conn)
        keys = src.keys()

        def col(name, default=None):
            return src[name] if name in keys and src[name] is not None else default

        new_messages_json = rewrite(src["messages"])
        old_anchors = chat_history.anchors(chat_history._retained_display(messages))
        new_anchors = chat_history.anchors(chat_history._retained_display(parse_messages(new_messages_json)))
        retained = _fork_retained(col("retained_history", "{}"), rewrite, old_anchors, new_anchors)

        # The fork is an open session: an archived project comes back with it.
        if col("kind") == "project" and col("project_id") is not None:
            _restore_project(conn, user_id, col("project_id"))
        conn.execute(
            """INSERT INTO chat_threads (id, user_id, title, title_state, model, archived, messages, context, tools,
               created_at, updated_at, active_at, kind, host_id, project_id, public_id, compaction, loaded_tools,
               retained_history, bypass_permissions, auto_permissions, recap_epoch, recap_start_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                tid, user_id, _fork_title(src["title"]), "user", src["model"] or "", 0,
                new_messages_json, col("context", ""), col("tools", json.dumps(DEFAULT_TOOLS)),
                ts, ts, ts, "chat" if col("kind") == ASSISTANT_KIND else col("kind", "chat") or "chat", col("host_id"), col("project_id"), public,
                rewrite(col("compaction", "{}")), col("loaded_tools", "[]"), retained,
                int(col("bypass_permissions", 0) or 0), int(col("auto_permissions", 0) or 0),
                int(col("recap_epoch", 0) or 0), rewrite(col("recap_start_id", "")),
            ),
        )
        if col("memory_off"):
            conn.execute("UPDATE chat_threads SET memory_off=1 WHERE id=?", (tid,))
        if col("kind") == "project" and col("project_id") is not None:
            from . import hosts

            hosts.projects_changed(conn, user_id)
        # Store the whole virtual transcript as the copy's base.
        provider_column = db.provider_column(conn)
        run_columns = [*columns.split(", "), provider_column]
        mapped = {"message", provider_column, "display_legs"}
        job_columns = _copyable_columns(conn, "command_jobs", jobs[0].keys()) if jobs else []
        for run in runs:
            names = run_columns
            values = []
            for name in names:
                value = run["provider_messages"] if name == "provider_base" else run[name]
                if name == "id":
                    value = id_map[str(value)]
                elif name == "thread_id":
                    value = tid
                elif name in ("parent_run_id", "root_run_id", "message_id") and value:
                    value = id_map.get(str(value), value)
                elif name == "request":
                    value = _fork_request(value, rewrite, pk, tid, bool(run["parent_run_id"]),
                                          old_anchors, new_anchors, steer_ids)
                elif name in mapped:
                    value = rewrite(value)
                values.append(value)
            conn.execute(
                f"INSERT INTO chat_runs ({','.join(names)}) VALUES ({','.join('?' * len(names))})",
                values,
            )
        # The copied runs and history keep the source's image references.
        chat_images.copy_thread(conn, pk, tid)
        for job in jobs:
            names = job_columns
            values = []
            for name in names:
                value = job[name]
                if name == "id":
                    value = id_map[str(value)]
                elif name == "thread_id":
                    value = tid
                elif name == "run_id" and value:
                    value = id_map.get(str(value), value)
                elif name == "delivered":
                    # A pending command result, like a child report, belongs only to the source.
                    value = 1
                values.append(value)
            conn.execute(
                f"INSERT INTO command_jobs ({','.join(names)}) VALUES ({','.join('?' * len(names))})",
                values,
            )
        for recap in conn.execute(
            "SELECT * FROM chat_recaps WHERE user_id=? AND thread_id=? AND state='ready'", (user_id, pk)
        ).fetchall():
            conn.execute(
                """INSERT INTO chat_recaps (user_id, thread_id, epoch, episode_id, anchor_id, fingerprint, text, suggestions,
                   state, manual, attempts, lease_token, next_at, quiet_since, model, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (user_id, tid, recap["epoch"], rewrite(recap["episode_id"]), rewrite(recap["anchor_id"]), recap["fingerprint"],
                 recap["text"], recap["suggestions"], "ready", recap["manual"], recap["attempts"], "", "", "", recap["model"], ts),
            )
        # The fork ends on the same question, so the board lists it too (app/chat_questions.py).
        for question in conn.execute(
            "SELECT message_id, question, options, created_at FROM chat_questions WHERE user_id=? AND thread_id=?", (user_id, pk)
        ).fetchall():
            conn.execute(
                "INSERT INTO chat_questions(thread_id,user_id,message_id,question,options,created_at) VALUES (?,?,?,?,?,?)",
                (tid, user_id, rewrite(question["message_id"]), question["question"], question["options"], question["created_at"]),
            )
            chat_tx._board_changed(user_id)
        for grant in conn.execute(
            "SELECT host_id, kind, value FROM chat_permission_grants WHERE user_id=? AND thread_id=?", (user_id, pk)
        ).fetchall():
            conn.execute(
                "INSERT OR IGNORE INTO chat_permission_grants(user_id, thread_id, host_id, kind, value, created_at) VALUES (?,?,?,?,?,?)",
                (user_id, tid, grant["host_id"], grant["kind"], grant["value"], ts),
            )
        for link in conn.execute("SELECT artifact_id FROM artifact_threads WHERE thread_id=?", (pk,)).fetchall():
            conn.execute("INSERT OR IGNORE INTO artifact_threads(artifact_id, thread_id) VALUES (?,?)", (link["artifact_id"], tid))
        result = store.publish_thread_view(conn, user_id, tid)
        store.remember(conn, user_id, command_id, fingerprint, result)
        return result
# The old name; the dashboard menu now says Fork.
duplicate_thread = fork_thread
def _project_sidebar_view(row) -> dict:
    from . import hosts

    thread_id = row["thread_id"] if "thread_id" in row.keys() else None
    updated = row["updated_at"] if "updated_at" in row.keys() and row["updated_at"] else row["created_at"]
    return {
        "id": int(row["id"]),
        "host_id": int(row["host_id"]),
        "host_alias": row["host_alias"] if "host_alias" in row.keys() else "",
        "name": row["name"],
        "remote_path": row["remote_path"],
        "default_model": row["default_model"] if "default_model" in row.keys() else "",
        "permission_mode": row["permission_mode"] if "permission_mode" in row.keys() else "project",
        "default_permissions": (row["default_permissions"] or "") if "default_permissions" in row.keys() else "",
        "thread_id": thread_id or None,
        "created_at": row["created_at"],
        "updated_at": updated,
        "running": bool(row["running"]) if "running" in row.keys() else False,
        "color": hosts.project_color(row["id"], row["color"] if "color" in row.keys() else ""),
        "logo_url": hosts.logo_url(row["id"], row["logo_rev"] if "logo_rev" in row.keys() else 0),
        "archived": bool(row["archived"]) if "archived" in row.keys() and row["archived"] else False,
        "archived_at": (row["archived_at"] or "") if "archived_at" in row.keys() else "",
        "sessions": int(row["sessions"] or 0) if "sessions" in row.keys() else 0,
        "last_active_at": (row["last_active_at"] or "") if "last_active_at" in row.keys() else "",
    }
_PROJECT_SIDEBAR_SQL = f"""
    SELECT p.id, p.host_id, p.name, p.remote_path, p.default_model, p.permission_mode, p.default_permissions,
           p.color, p.logo_rev, p.archived, p.archived_at,
           (SELECT COUNT(*) FROM chat_threads c
            WHERE c.user_id=p.user_id AND c.project_id=p.id AND c.kind='project') AS sessions,
           (SELECT MAX(c.updated_at) FROM chat_threads c
            WHERE c.user_id=p.user_id AND c.project_id=p.id AND c.kind='project') AS last_active_at,
           p.created_at, CASE WHEN p.updated_at IS NULL OR p.updated_at='' THEN p.created_at ELSE p.updated_at END AS updated_at,
           h.alias AS host_alias,
           (SELECT t.public_id FROM chat_threads t
            WHERE t.user_id=p.user_id AND t.host_id=p.host_id AND t.project_id=p.id AND t.archived=0
            ORDER BY t.updated_at DESC, t.id DESC LIMIT 1) AS thread_id,
           EXISTS (
             SELECT 1 FROM chat_threads t
             WHERE t.user_id=p.user_id AND t.host_id=p.host_id AND t.project_id=p.id
               AND t.archived=0 AND {_THREAD_RUNNING_SQL}
           ) AS running
    FROM user_projects p
    JOIN user_hosts h ON h.id=p.host_id AND h.user_id=p.user_id
    WHERE p.user_id=?
"""
def list_sidebar_projects(user_id: int, conn=None) -> list[dict]:
    sql = _PROJECT_SIDEBAR_SQL + " ORDER BY h.sort_order, h.alias, p.name"
    rows = conn.execute(sql, (user_id,)).fetchall() if conn is not None else db.fetchall(sql, (user_id,))
    return [_project_sidebar_view(row) for row in rows]
def search_projects(user_id: int, q: str) -> list[dict]:
    words = search_words(q)
    if not words:
        return []
    match = ("(LOWER(p.name) LIKE ? ESCAPE '\\' OR LOWER(IFNULL(p.remote_path,'')) LIKE ? ESCAPE '\\'"
             " OR LOWER(IFNULL(h.alias,'')) LIKE ? ESCAPE '\\')")
    rows = db.fetchall(
        _PROJECT_SIDEBAR_SQL + f" AND {' AND '.join(match for _ in words)} ORDER BY h.sort_order, h.alias, p.name LIMIT 50",
        (user_id, *(arg for word in words for arg in (_like(word),) * 3)),
    )
    return [_project_sidebar_view(row) for row in rows]
def _match_project_row(conn, user_id: int, host_id: int, cwd: str):
    cwd = _norm_remote_path(cwd)
    rows = conn.execute(
        "SELECT * FROM user_projects WHERE user_id=? AND host_id=?",
        (user_id, host_id),
    ).fetchall()
    exact = [row for row in rows if _norm_remote_path(row["remote_path"]) == cwd]
    if exact:
        return exact[0]
    if not cwd:
        return None
    prefixes = []
    for row in rows:
        root = _norm_remote_path(row["remote_path"])
        if root and (cwd == root or cwd.startswith(root + "/")):
            prefixes.append((len(root), row))
    if not prefixes:
        return None
    prefixes.sort(key=lambda item: -item[0])
    return prefixes[0][1]
def _unique_project_name(conn, user_id: int, host_id: int, name: str) -> str:
    base = _clean_title(name) or "project"
    candidate = base
    n = 2
    while conn.execute(
        "SELECT 1 AS ok FROM user_projects WHERE user_id=? AND host_id=? AND name=?",
        (user_id, host_id, candidate),
    ).fetchone():
        suffix = f" {n}"
        candidate = (base[: TITLE_MAX - len(suffix)] + suffix).strip()
        n += 1
        if n > 50:
            candidate = (base[:40] + " " + new_public_id()[:8]).strip()
            break
    return candidate
def promote_working_session(user_id: int, thread_id, *, host_id=None, cwd: str = "", path: str = "", tool: str = "",
                            existing_only: bool = False):
    """Turn a regular chat into a project session. Messages and thread notes stay as they are.

    existing_only binds only to a project the user already has at that path,
    never creates one: used for writes the permission gate did not mark
    promotable (absolute paths from a home root, approved writes, subagents)."""
    from . import chat_store as store, chat_tx

    if tool and tool not in _FILE_PROMOTE_TOOLS:
        return None
    hid = None
    if host_id is not None and host_id != "":
        try:
            hid = int(host_id)
        except (TypeError, ValueError):
            hid = None
    root = _session_root(cwd, path, tool=tool)
    with store.transaction() as conn:
        pk = resolve_thread_pk(user_id, thread_id, conn)
        if pk is None:
            return None
        # Run before thread: finalization locks the run row first, so locking
        # the thread here and then the run would deadlock against it.
        run = conn.execute(
            """SELECT id, request FROM chat_runs
               WHERE thread_id=? AND user_id=? AND status IN ('queued','running') AND parent_run_id IS NULL""",
            (pk, user_id),
        ).fetchone()
        # Locked: parallel writes of one tool round promote concurrently, and
        # each would otherwise see the chat unpromoted and add a project.
        row = chat_tx.lock_thread(conn, pk, user_id)
        if row is None:
            return None
        keys = row.keys()
        kind = row["kind"] if "kind" in keys and row["kind"] else "chat"
        if kind == "project" and row["project_id"] is not None or kind == ASSISTANT_KIND:
            return None
        if hid is None and "host_id" in keys and row["host_id"] is not None:
            try:
                hid = int(row["host_id"])
            except (TypeError, ValueError):
                hid = None
        host = None
        if hid is not None:
            host = conn.execute(
                "SELECT id, alias, default_cwd FROM user_hosts WHERE id=? AND user_id=?",
                (hid, user_id),
            ).fetchone()
        if host is None:
            return None
        hid = int(host["id"])
        if not root or _temp_root(root):
            return None
        proj = _match_project_row(conn, user_id, hid, root)
        if proj is not None:
            # A match from the snapshot may have moved to a different host or path.
            if conn.execute("SELECT id FROM user_projects WHERE id=? AND user_id=? AND host_id=? AND remote_path=?"
                            + db.for_update(conn), (proj["id"], user_id, hid, proj["remote_path"])).fetchone() is None:
                return None
        else:
            if existing_only or tool not in _FILE_PROMOTE_TOOLS or _generic_remote_root(root):
                return None
            name = _unique_project_name(conn, user_id, hid, root.rsplit("/", 1)[-1] or host["alias"] or "project")
            ts = db.now()
            conn.execute(
                """INSERT INTO user_projects(
                    user_id, host_id, name, remote_path, notes, default_model, permission_mode, created_at, updated_at
                ) VALUES (?,?,?,?,?,?,?,?,?)""",
                (user_id, hid, name, root, "", "", "project", ts, ts),
            )
            pid = db.last_id(conn)
            proj = conn.execute("SELECT * FROM user_projects WHERE id=?", (pid,)).fetchone()
        conn.execute(
            """UPDATE chat_threads
               SET kind='project', host_id=?, project_id=?, updated_at=?, revision=revision+1
               WHERE id=? AND user_id=?""",
            (hid, int(proj["id"]), db.now(), pk, user_id),
        )
        req = _stored_request(run["request"]) if run else None
        if run and req is None:
            logger.warning("Run %s request is unreadable; promoted without rebinding it", run["id"])
        if req is not None:
            agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
            agent["coding"] = True
            agent["project_session"] = True
            agent["bound_host_id"] = hid
            agent["bound_cwd"] = proj["remote_path"]
            req["agent"] = agent
            conn.execute("UPDATE chat_runs SET request=? WHERE id=?", (store.dumps(req), run["id"]))
        # A new project, or one more session in an existing one.
        from . import hosts

        _restore_project(conn, user_id, int(proj["id"]))
        hosts.projects_changed(conn, user_id)
        return store.publish_thread_view(conn, user_id, pk)
def move_thread_to_project(user_id: int, thread_id, host_id, project_id, *, expected_revision=None, command_id=None) -> dict | None:
    """Make a chat (or another project's session) a session of this project.
    Messages and notes stay; the next turn runs in the project's folder.
    No host and no project moves a session back to the plain chats."""
    from . import chat_store as store, hosts

    detach = host_id is None and project_id is None
    try:
        hid, pid = (None, None) if detach else (int(host_id), int(project_id))
    except (TypeError, ValueError):
        raise ChatValidationError("host_id and project_id must be integers", 422) from None
    with store.transaction() as conn:
        fingerprint, previous = store.command(conn, user_id, command_id, ["move_project", thread_id, hid, pid, expected_revision])
        if previous is not None:
            return previous
        pk = resolve_thread_pk(user_id, thread_id, conn)
        if pk is None:
            return None
        row = conn.execute("SELECT revision, kind FROM chat_threads WHERE id=? AND user_id=?", (pk, user_id)).fetchone()
        if row is None:
            return None
        if row["kind"] == ASSISTANT_KIND:
            raise ChatValidationError("the assistant's thread cannot join a project", 409)
        store.check_revision(row["revision"], expected_revision)
        # A running turn keeps the folder it started with; moving it mid-run
        # would change its permission scope under it.
        if conn.execute("SELECT 1 FROM chat_runs WHERE thread_id=? AND status IN ('queued','running')", (pk,)).fetchone():
            raise ChatValidationError("Wait for the running turn and its subagents to finish, or stop them, before moving this chat.", 409)
        # Run, thread, project: a project move locks in the same order. Check
        # the host on the current project row, not the earlier snapshot.
        _lock_revision(conn, "chat_threads", "revision", row["revision"], "id=? AND user_id=?", (pk, user_id))
        proj = None
        if not detach:
            proj = conn.execute(
                "SELECT id, archived FROM user_projects WHERE id=? AND user_id=? AND host_id=?" + db.for_update(conn),
                (pid, user_id, hid),
            ).fetchone()
            if proj is None:
                raise ChatValidationError("project not found", 404)
        ts = db.now()
        conn.execute(
            """UPDATE chat_threads
               SET kind=?, host_id=?, project_id=?, archived_by_project=0, updated_at=?, revision=revision+1
               WHERE id=? AND user_id=?""",
            ("chat" if detach else "project", hid, pid, ts, pk, user_id),
        )
        # Moving into an archived project unarchives it, as a new session does.
        if proj is not None and int(proj["archived"] or 0):
            hosts.set_project_archived(conn, user_id, pid, False)
        # Both projects' session counts changed.
        hosts.projects_changed(conn, user_id)
        result = store.publish_thread_view(conn, user_id, pk)
        store.remember(conn, user_id, command_id, fingerprint, result)
    return result
