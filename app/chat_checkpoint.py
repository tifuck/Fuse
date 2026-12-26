"""Durable state snapshots (checkpoint cadence) and compaction/meter persistence."""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
import threading
import time

from . import db, chat_images, chat_schema, chat_tx, chat_pub, chat_views, chat_snapshots
from .database_errors import is_lock_conflict

logger = logging.getLogger(__name__)



# Durable state snapshot cadence for live runs. Events (patches, tools,
# permissions) are published immediately through the group committer; the
# chat_runs message/request rewrite is only a restart-durability snapshot, so
# it is throttled. Durable flushes (permission events, compaction, round
# transitions) force an immediate snapshot; deferred ones (tool and phase
# events) publish at once and wait for the same size-based interval.
# Snapshot readers must not treat the user event cursor as "included in the
# row": checkpoint stamps each run with the last committed cursor its state
# write covers (_state_cursors), and snapshots clamp event_cursor to it so a
# reconnecting client replays the intervening patches instead of skipping
# them. Large replies have one full snapshot plus a bounded suffix;
# replay covers the gap on reconnect.
STATE_WRITE_SECONDS = 2.0
# Tries for one state write that loses a lock conflict to a concurrent run write.
STATE_WRITE_ATTEMPTS = 3
_state_write_at: dict[str, float] = {}
_state_cursors: dict[str, int] = {}
# Runs whose latest flush published events but skipped the durable row
# rewrite; their flush loop owes a trailing snapshot once the burst ends.
_state_dirty: set[str] = set()
# The activity such a skipped flush computed: the next row write carries it.
_state_activity: dict[str, dict | None] = {}
# Steered runs: the display projection last published, with the request and
# message digests the row held then. While the row still holds them it is the
# next patch's base, so a throttled tick need not read the message back.
_display_previous: dict[str, tuple[str, str, dict]] = {}


def durable_state_cursor(run_id: str) -> int | None:
    """Last committed event cursor that the run's durable row reflects."""
    return _state_cursors.get(str(run_id))


def state_cursor_snapshot(user_id=None) -> dict:
    """Stamps to use for one snapshot; take them BEFORE its transaction's
    first read. A stamp is set only after its row write commits, so a stamp
    taken first is covered by any row the later snapshot sees. A stamp read
    after the snapshot can belong to a newer row the snapshot cannot see,
    and clamping to it would skip patches the returned row lacks.

    With user_id, key None holds the user's committed event cursor read at
    the same moment: the clamp for a run not stamped yet. A run's row write
    commits before its patches publish, so every one of its events at or
    below that cursor is already in any row the snapshot sees."""
    stamps: dict = dict(_state_cursors)
    if user_id is not None:
        pre = chat_tx.committed_cursor(user_id)
        if pre is None:
            row = db.fetchone("SELECT cursor FROM chat_event_cursors WHERE user_id=?", (user_id,))
            pre = int(row["cursor"]) if row else 0
        stamps[None] = pre
    return stamps


def state_write_pending(run_id, due=False) -> bool:
    """Whether a throttled flush left the run's row behind its published
    events; with due, only once the row's write interval has passed."""
    return run_id in _state_dirty and (not due or _state_due(run_id, time.monotonic()))


def _forget_state_cursor(run_id: str) -> None:
    _state_cursors.pop(str(run_id), None)


def stamp_state_cursor(run_id, user_id) -> None:
    """Record the committed cursor the run's durable row now covers.

    Called right after a state-write commit (and again once publication
    committed): every event published so far is covered by the cumulative
    message just persisted. Reading after publication lets the stamp include
    the flush's own event, so snapshot cursors advance past durable
    boundaries; when the group committer defers the commit the value simply
    stays one event behind (conservative, replay covers the gap)."""
    stamped = chat_tx.committed_cursor(user_id)
    if stamped is not None:
        _state_cursors[str(run_id)] = stamped


def _pending_folds(row, request, folded) -> list[dict]:
    """A child's compaction folds not yet frozen. Marks them on request (a
    mutable copy), whose display then starts after them: the seed, its user
    count and the follow-up marks belong to the frozen leg."""
    if not folded or not row["parent_run_id"]:
        return []
    agent = request.get("agent") if isinstance(request.get("agent"), dict) else {}
    done = set(agent.get("folded_ids") or [])
    folds = [fold for fold in folded if fold.get("id") not in done]
    if folds:
        agent["folded_ids"] = [*(agent.get("folded_ids") or []), *(fold["id"] for fold in folds)][-64:]
        agent.pop("followup_marks", None)
        request["agent"] = agent
        request["display_seed"] = []
        request["display_seed_users"] = 0
    return folds


def _frozen_legs(conn, run_id, message_id, stored_request, folds) -> str:
    """display_legs with each fold's view frozen in, read in the caller's
    write transaction."""
    stored = conn.execute("SELECT display_legs,provider_messages FROM chat_runs WHERE id=?", (run_id,)).fetchone()
    run = {"id": run_id, "message_id": message_id, "status": "running", "request": stored_request,
           "provider_messages": stored["provider_messages"] if stored else None,
           "display_legs": stored["display_legs"] if stored else None}
    for fold in folds:
        run["message"] = fold["message"]
        run["display_legs"] = chat_views.freeze_child_display(run)
        # A later fold of the same batch starts where this one ended.
        run.update(request={"display_seed": [], "display_seed_users": 0}, provider_messages=None)
    return chat_tx.dumps(run["display_legs"])


def checkpoint(run_id, message, events=None, durable=True, future=None, folded=None, defer=False):
    # Plain read: no write transaction, no row locks. Heavy work (strict
    # re-parse, projection) never shares a transaction with publication, so
    # concurrent subagents cannot serialize on each other's payloads.
    row = _checkpoint_row(run_id)
    # A disowned leg's row was requeued only after the disown: a row read
    # before that is caught by the request guard below, one read after by
    # the flag.
    disowned = _leg_disowned(run_id)
    if row is None or row["status"] not in chat_tx.ACTIVE or disowned:
        if not disowned:  # else the id's write debt is the new leg's
            _state_dirty.discard(run_id)
            _state_activity.pop(run_id, None)
        if future is not None:
            chat_pub._resolve_future(future, None)
        return
    now = time.monotonic()
    # defer (tool and phase events): publish now, rewrite the row only once
    # its interval is due. Rewriting a long reply (megabytes, hundreds of
    # tools) on every tool event made a run's writes quadratic in its tools.
    deferred = durable and defer and row["status"] != "queued" and not _state_due(run_id, now)
    if (durable and not deferred) or row["status"] == "queued":
        # Durable boundaries (permission events, round transitions, the
        # final flush, a deferred flush once written) keep the strict shape
        # check: what restart recovery reads back must parse under the same
        # rules as the seed.
        message = chat_views._message(message, row["message_id"])
    else:
        # Periodic token flushes re-send the Output snapshot, which grew from
        # a strictly parsed seed and was capped as it was built. Re-parsing
        # every tool output on each 200ms tick is the dominant CPU cost of
        # many concurrent streams.
        message = {**message, "id": row["message_id"], "role": "assistant"}
    stored_request, guard = _checkpoint_request(run_id, row)
    request = _mutable_request(stored_request)
    request_changed = False
    # The activity lives in its own column: in request.agent every phase
    # change rewrote the whole request (a subagent's carries its seed).
    stored_activity = _stored_activity(row, stored_request)
    # A queued row is a new leg: a skipped flush's activity was the old one's.
    activity = stored_activity if row["status"] == "queued" else _state_activity.get(run_id, stored_activity)
    for item in events or []:
        event = item.get("fuse") or {}
        if event.get("event") == "activity" and event.get("phase") in ("model", "calling", "tools"):
            activity = dict(event)
        elif event.get("event") == "tool" and event.get("status") == "running":
            activity = {"phase": "tools", "tool_id": event.get("id")}
        elif event.get("event") == "heartbeat":
            act = activity if isinstance(activity, dict) else {}
            if act.get("phase") in ("tools", "model", "calling"):
                activity = {**act, "heartbeat": True}
            else:
                activity = {"phase": "waiting", "heartbeat": True}
        elif event.get("event") == "context" and event.get("phase") == "compacted":
            request.setdefault("agent", {})["history_output_floor"] = len(message.get("content") or "")
            request_changed = True
    activity_changed = activity != stored_activity
    if row["parent_run_id"]:
        if "display_seed" not in request and isinstance(request.get("messages"), list):
            # Once provider_messages is saved, request.messages is gone and
            # the panel projects the transcript itself (no seed needed).
            request["display_seed"] = request["messages"]
            request_changed = True
        if any(s.get("type") == "marker" and s.get("kind") == "compaction" and s.get("summary") for s in message.get("segments") or []):
            # The live handoff marker owns the post-compaction projection.
            if request.get("display_seed") != [] or request.get("display_seed_users"):
                request["display_seed"] = []
                request["display_seed_users"] = 0
                request_changed = True
    folds = _pending_folds(row, request, folded)
    if folds:
        request_changed = True
    if row["status"] == "queued" and isinstance(request.get("agent"), dict):
        if request["agent"].pop("steer_closed", None) is not None:
            request_changed = True
    steer_parts = (request.get("agent") or {}).get("display_parts") or []
    awaiting_steer = any(part.get("awaiting_delivery") for part in steer_parts)
    if awaiting_steer:
        chat_views._advance_steer_display(request, message)
        request_changed = True
    payload = {"run_id": run_id, "message_id": row["message_id"]}
    if row["parent_run_id"]:
        payload["current"] = chat_views.agent_current_activity(message, activity)
    projected = chat_views.display_messages(request, message, row["message_id"], live=True)
    materialize_thread = False
    if (request.get("agent") or {}).get("display_parts"):
        from .chat_runs import _segments_patch, _text_patch

        cached = _display_previous.get(run_id)
        published = cached is not None and cached[:2] == (guard, row["message_version"] or row["message_digest"])
        if published:
            previous = cached[2]
        else:
            previous = chat_views.display_messages(stored_request, _checkpoint_message(run_id, row), row["message_id"], live=True)
        if set(projected) != set(previous):
            materialize_thread = True
        old, current = previous[row["message_id"]], projected[row["message_id"]]
        patch = {"event": "message.patch", "elapsedMs": current.get("elapsedMs"), "usage": current.get("usage"), "error": current.get("error", "")}
        source_patch = next((entry.get("fuse") for entry in events or [] if (entry.get("fuse") or {}).get("event") == "message.patch"), None)
        if source_patch and type(source_patch.get("streamOut")) is int and source_patch["streamOut"] >= 0:
            patch["streamOut"] = source_patch["streamOut"]
        for key in ("streamGen", "streamMs"):
            if source_patch and type(source_patch.get(key)) is int:
                patch[key] = source_patch[key]
        for field in ("content", "reasoning"):
            patch[field] = _text_patch(old.get(field) or "", current.get(field) or "")
        segments = _segments_patch(old.get("segments") or [], current.get("segments") or [])
        if segments:
            patch["segments"] = segments
        # The reply's own tools change by this tick's tool events, as an
        # unsteered run's do. The whole list, every output included, goes only
        # when tools moved between replies or a change came without an event,
        # and always for a subagent (its agent.tick counts the list).
        tools, before = current.get("tools") or [], old.get("tools") or []
        prior = {tool.get("id"): tool for tool in before}
        evented = {(entry.get("fuse") or {}).get("id") for entry in events or [] if (entry.get("fuse") or {}).get("event") == "tool"}
        by_events = (published and not materialize_thread and not row["parent_run_id"]
                     and [tool.get("id") for tool in tools[:len(before)]] == [tool.get("id") for tool in before]
                     and all(tool.get("id") in evented for tool in tools if prior.get(tool.get("id")) != tool))
        own = {tool.get("id") for tool in tools}
        extra_events = [entry for entry in events or [] if entry.get("fuse") and (
            entry["fuse"].get("event") not in ("tool", "message.patch") or (by_events and entry["fuse"].get("event") == "tool" and entry["fuse"].get("id") in own))]
        payload.update(events=[{"fuse": patch}, *extra_events], permissions=current.get("permissions") or [],
                       updates=[msg for mid, msg in projected.items() if mid != row["message_id"] and msg != previous.get(mid)])
        if not by_events:
            payload["tools"] = tools
    else:
        payload.update({"events": events} if events is not None else {"message": message})
        # Subagent checkpoints travel as agent.progress; the dock permission
        # queue is fed from payload.permissions (the raw events array is
        # only replayed when the child's own panel is open). Without this
        # key an ask raised inside a child never renders and times out.
        payload["permissions"] = message.get("permissions") or []
    if row["parent_run_id"]:
        payload["parent_run_id"] = row["parent_run_id"]
        payload["root_run_id"] = row["root_run_id"]
        kind = "agent.progress"
    else:
        kind = "run.progress"

    # 1) Durable state snapshot, own transaction, per-run row lock only.
    force_state = (
        (durable and not deferred)
        or row["status"] == "queued"
        or awaiting_steer
        or materialize_thread
        or bool(folds)
    )
    if not force_state:
        force_state = _state_due(run_id, now)
        if len(_state_write_at) > 4096:
            cutoff = now - 600.0
            for ident, stamp in list(_state_write_at.items()):
                if stamp < cutoff:
                    _state_write_at.pop(ident, None)
                    _state_cursors.pop(ident, None)
                    _state_dirty.discard(ident)
                    _state_activity.pop(ident, None)
                    _request_cache.pop(ident, None)
                    _state_sizes.pop(ident, None)
                    chat_snapshots.forget(ident)
                    _display_previous.pop(ident, None)
    if request_changed and request == stored_request:
        # e.g. a repeated heartbeat: rewriting identical bytes is pure cost.
        request_changed = False
    if force_state:
        if deferred:
            # Written after all (a steer, fold or new thread row forced it).
            message = chat_views._message(message, row["message_id"])
        for attempt in range(1, STATE_WRITE_ATTEMPTS + 1):
            try:
                with chat_tx.transaction() as conn:
                    # Optimistic concurrency: without the old cross-read row lock, a
                    # concurrent finish/save_turn_progress/seal between our read and
                    # this write must not be clobbered by stale state. updated_at has
                    # second granularity, so the request itself is the version: its
                    # stored digest (or, before that column exists, the blob).
                    # Rowcount 0 means superseded — events still publish, the state
                    # snapshot is simply skipped.
                    # Lock order matches finish_run: chat_runs before chat_threads
                    # before the event cursor.
                    # Only changed columns travel: a token flush leaves the request
                    # alone, a heartbeat or phase change the message too.
                    message_json = chat_tx.dumps(message)
                    changes = chat_snapshots.message_changes(row, message, message_json)
                    if request_changed:
                        changes["request"] = chat_tx.dumps(request)
                    if activity_changed:
                        changes["activity"] = chat_tx.dumps(activity) if activity is not None else None
                    if folds:
                        changes["display_legs"] = _frozen_legs(conn, run_id, row["message_id"], stored_request, folds)
                    cur = conn.execute(
                        f"UPDATE chat_runs SET {''.join(f'{column}=?,' for column in changes)}status='running',updated_at=? "
                        "WHERE id=? AND status IN ('queued','running') AND " + _request_guard_sql(guard) + " AND message_digest=?",
                        (*changes.values(), db.now(), run_id, guard, row["message_digest"]),
                    )
                    _state_sizes[run_id] = len(message_json)
                    _remember_request(conn, run_id, request if request_changed else stored_request, cur, guard, request_changed)
                    if materialize_thread and getattr(cur, "rowcount", 1):
                        thread = chat_tx.lock_thread(conn, row["thread_id"], row["user_id"])
                        stored = chat_schema.stored_messages(thread["messages"]) if thread else None
                        if thread and stored is None:
                            logger.error("Thread %s transcript is unreadable; not materializing run %s", row["thread_id"], run_id)
                        elif thread:
                            materialized = chat_views._project_thread_messages(stored, projected, request)
                            change, values = chat_snapshots.thread_change(conn, thread, materialized)
                            conn.execute(f"UPDATE chat_threads SET {change},revision=revision+1 WHERE id=?", (*values, row["thread_id"]))
                            chat_tx.thread_event(conn, row["user_id"], row["thread_id"], transcript_changed=True)
                    wrote = bool(getattr(cur, "rowcount", 1))
                break
            except Exception as exc:
                # A deadlock victim (1213) or lock wait timeout (1205) rolled the
                # whole write back: run it again rather than failing the run.
                if attempt == STATE_WRITE_ATTEMPTS or not is_lock_conflict(exc):
                    raise
                logger.warning("Run state checkpoint hit lock contention; retrying (attempt %d)", attempt)
                time.sleep(random.uniform(0.02, 0.1) * attempt)
        _state_write_at[run_id] = now
        if wrote:
            stamp_state_cursor(run_id, row["user_id"])
            _state_dirty.discard(run_id)
            _state_activity.pop(run_id, None)
            if steer_parts and run_id in _request_cache:
                _display_previous[run_id] = (_request_cache[run_id][0], hashlib.md5(message_json.encode("ascii")).hexdigest(), projected)
        else:
            _display_previous.pop(run_id, None)
            # Superseded: the row does not hold this state, so the cursor must
            # not claim it does. Keep the debt; the flush loop retries.
            _state_dirty.add(run_id)
            if activity_changed:
                _state_activity[run_id] = activity
            force_state = False
    else:
        # Events still publish through the group committer, but the durable
        # row now lags them; the run's flush loop must catch it up (see
        # flush_pending_state) or a quiet stream leaves the tail undurable.
        _state_dirty.add(run_id)
        if activity_changed:
            _state_activity[run_id] = activity
        else:
            _state_activity.pop(run_id, None)
        if steer_parts and "message_digest" in row.keys():
            _display_previous[run_id] = (guard, row["message_version"] or row["message_digest"], projected)

    # 2) Publication through the group committer (tiny batched transaction).
    # The guard drops progress for a run that finalized while this checkpoint
    # was in flight, so a terminal event can never be followed by stale patches.
    chat_pub.publish(row["user_id"], kind, row["thread_id"], payload, guard_run=run_id, future=future,
                     stale=_leg_disown_check(run_id))
    if force_state:
        # Without a live group committer publish() already committed, so the
        # cursor read now includes this checkpoint's own event; refine the
        # stamp so snapshot cursors advance past the durable boundary.
        stamp_state_cursor(run_id, row["user_id"])
        return True
    return None


def flush_pending_state(run_id, message, future=None, folded=None):
    """Trailing durable snapshot for a run whose last flush was throttled.

    The skipped checkpoint's events already committed through the group
    committer; only the chat_runs row lags. When the stream goes quiet no
    later flush carries the tail, so the flush loop calls this on its idle
    ticks: same optimistic request guard as checkpoint, strict shape check,
    and no publication (nothing new to tell clients)."""
    row = _checkpoint_row(run_id)
    disowned = _leg_disowned(run_id)
    if row is None or row["status"] not in chat_tx.ACTIVE or disowned:
        if not disowned:
            _state_dirty.discard(run_id)
            _state_activity.pop(run_id, None)
        if future is not None:
            chat_pub._resolve_future(future, None)
        return
    message = chat_views._message(message, row["message_id"])
    stored_request, guard = _checkpoint_request(run_id, row)
    request = _mutable_request(stored_request)
    folds = _pending_folds(row, request, folded)
    message_json = chat_tx.dumps(message)
    changes = chat_snapshots.message_changes(row, message, message_json)
    if folds:
        changes["request"] = chat_tx.dumps(request)
    stored_activity = _stored_activity(row, stored_request)
    activity = stored_activity if row["status"] == "queued" else _state_activity.get(run_id, stored_activity)
    if activity != stored_activity:
        changes["activity"] = chat_tx.dumps(activity) if activity is not None else None
    with chat_tx.transaction() as conn:
        if folds:
            changes["display_legs"] = _frozen_legs(conn, run_id, row["message_id"], stored_request, folds)
        cur = conn.execute(
            f"UPDATE chat_runs SET {''.join(f'{column}=?,' for column in changes)}status='running',updated_at=? "
            "WHERE id=? AND status IN ('queued','running') AND " + _request_guard_sql(guard) + " AND message_digest=?",
            (*changes.values(), db.now(), run_id, guard, row["message_digest"]),
        )
        _remember_request(conn, run_id, request if folds else stored_request, cur, guard, bool(folds))
        wrote = bool(getattr(cur, "rowcount", 1))
    _state_write_at[run_id] = time.monotonic()
    _state_sizes[run_id] = len(message_json)
    if wrote:
        stamp_state_cursor(run_id, row["user_id"])
        _state_dirty.discard(run_id)
        _state_activity.pop(run_id, None)
        if folds:
            _display_previous.pop(run_id, None)
        cached = _display_previous.get(run_id)
        if cached is not None:
            # Same output as the last publish: clients still hold its projection.
            _display_previous[run_id] = (cached[0], hashlib.md5(message_json.encode("ascii")).hexdigest(), cached[2])
    if future is not None:
        chat_pub._resolve_future(future, None)
    return wrote


# Checkpoints run several times a second per live run. Reading the request and
# message blobs back each time (megabytes for long subagents) dominated their
# cost, so the row read carries only the request digest; the parsed request is
# cached per run and re-read only when another writer changed it.
_request_cache: dict[str, tuple[str, dict]] = {}
_digest_column: tuple[object, frozenset] | None = None


def _run_columns() -> frozenset:
    """chat_runs column names, looked up once per pool. Not inside a
    transaction the first time: the lookup takes a second connection."""
    global _digest_column
    conn = db.connect()
    if _digest_column is None or _digest_column[0] is not conn:
        present = frozenset(column[1] for column in db.fetchall("PRAGMA table_info(chat_runs)"))
        _request_cache.clear()
        _digest_column = (conn, present)
    return _digest_column[1]


def _has_request_digest() -> bool:
    """Whether chat_runs.request_digest exists (scripts/sql/2026-09-25-*)."""
    return "request_digest" in _run_columns()


_request_texts: dict[str, tuple[str, str]] = {}
_request_texts_lock = threading.Lock()


def request_column() -> str:
    """What a hot reader selects for the run request: the stored digest where
    the column exists (request_text resolves it), else the request itself."""
    return "request_digest" if _has_request_digest() else "request"


def request_text(conn, run_id, row) -> str:
    """The stored request of a row read with request_column().

    A live run's request is read some twenty times a tool round, and its
    frozen system prompt and tool schemas alone are ~60 KB: the text is
    fetched again only when the stored digest moved. conn=None reads outside
    a transaction."""
    if "request" in row.keys():
        return row["request"] or ""
    cached = _request_texts.get(run_id)
    if cached is not None and cached[0] == row["request_digest"]:
        return cached[1]
    sql = "SELECT request,request_digest FROM chat_runs WHERE id=?"
    fresh = (conn.execute(sql, (run_id,)).fetchone() if conn is not None else db.fetchone(sql, (run_id,)))
    if fresh is None:
        return ""
    remember_request_text(run_id, fresh["request"] or "", fresh["request_digest"])
    return fresh["request"] or ""


def remember_request_text(run_id, text, digest=None) -> None:
    """Cache a request this process read or wrote. A write that then rolls
    back leaves a digest no row holds, which simply never matches."""
    if not _has_request_digest():
        return
    if digest is None:
        digest = hashlib.md5(text.encode("utf-8", "surrogateescape")).hexdigest()
    with _request_texts_lock:
        _request_texts.pop(run_id, None)
        _request_texts[run_id] = (digest, text)
        while len(_request_texts) > 512:
            _request_texts.pop(next(iter(_request_texts)))


def _checkpoint_row(run_id):
    if not _has_request_digest():
        return db.fetchone(
            "SELECT id,status,message_id,user_id,thread_id,parent_run_id,root_run_id,request,message,message_delta,message_digest,message_version,activity,updated_at FROM chat_runs WHERE id=?",
            (run_id,),
        )
    # The stored message_digest column (scripts/sql/2026-11-20-run-sweeps.sql)
    # saves hashing the message on every read.
    message_digest = "message_digest" if "message_digest" in _run_columns() else "MD5(message) AS message_digest"
    row = db.fetchone(
        "SELECT id,status,message_id,user_id,thread_id,parent_run_id,root_run_id,request_digest,activity,"
        f"{message_digest},message_version,updated_at FROM chat_runs WHERE id=?",
        (run_id,),
    )
    if row is None or row["status"] not in chat_tx.ACTIVE:
        _request_cache.pop(run_id, None)
        _display_previous.pop(run_id, None)
    return row


def _checkpoint_request(run_id, row):
    """Return (stored request, guard value) for a _checkpoint_row row.

    The request is shared with the cache: callers copy it (_mutable_request)
    before changing anything. The guard is the digest the request was read
    at, or the raw blob when the digest column does not exist yet."""
    if not _has_request_digest():
        raw = row["request"] or ""
        return json.loads(raw or "{}"), raw
    cached = _request_cache.get(run_id)
    if cached is not None and cached[0] == row["request_digest"]:
        return cached[1], cached[0]
    fresh = db.fetchone("SELECT request,request_digest FROM chat_runs WHERE id=?", (run_id,))
    if fresh is None:
        return {}, row["request_digest"]
    request = json.loads(fresh["request"] or "{}")
    _request_cache[run_id] = (fresh["request_digest"], request)
    return request, fresh["request_digest"]


def _checkpoint_message(run_id, row):
    if "message" not in row:
        row = db.fetchone("SELECT message,message_delta FROM chat_runs WHERE id=?", (run_id,))
    return chat_snapshots.message(row) if row else {}


def _stored_activity(row, request):
    raw = row["activity"] if "activity" in row.keys() else None
    if raw:
        try:
            value = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            value = None
        if isinstance(value, dict):
            return value
    agent = request.get("agent") if isinstance(request.get("agent"), dict) else {}
    return agent.get("activity") if isinstance(agent.get("activity"), dict) else None


# Throttled (token) state writes of a large message come further apart: up to
# 10 s at 640 KB. Events still publish at once; snapshots replay the gap.
_state_sizes: dict[str, int] = {}


def _state_interval(run_id) -> float:
    return min(10.0, max(STATE_WRITE_SECONDS, _state_sizes.get(run_id, 0) / (64 * 1024)))


def _state_due(run_id, now) -> bool:
    last = _state_write_at.get(run_id)
    return last is None or now - last >= _state_interval(run_id)


def clear_run_state(run_id) -> None:
    """Forget this process's per-run write state once the run is terminal."""
    _state_write_at.pop(run_id, None)
    _forget_state_cursor(run_id)
    _state_dirty.discard(run_id)
    _state_activity.pop(run_id, None)
    _request_cache.pop(run_id, None)
    _state_sizes.pop(run_id, None)
    chat_snapshots.forget(run_id)
    _display_previous.pop(run_id, None)
    with _request_texts_lock:
        _request_texts.pop(run_id, None)


def _mutable_request(request):
    """Copy every level checkpoint() mutates: top-level keys, agent keys and
    steer display parts. Everything else stays shared with the cache."""
    out = dict(request)
    agent = out.get("agent")
    if isinstance(agent, dict):
        agent = dict(agent)
        parts = agent.get("display_parts")
        if isinstance(parts, list):
            agent["display_parts"] = [dict(part) if isinstance(part, dict) else part for part in parts]
        out["agent"] = agent
    return out


def _leg_disowned(run_id) -> bool:
    from .chat_runs import leg_disowned

    return leg_disowned(run_id)


def _leg_disown_check(run_id):
    from .chat_runs import leg_disown_check

    return leg_disown_check(run_id)


def _request_guard_sql(guard) -> str:
    return "request_digest=?" if _has_request_digest() else "COALESCE(request,'')=?"


def _remember_request(conn, run_id, request, cur, guard, rewritten):
    """Keep the cache on the digest this transaction left, or drop it."""
    if not _has_request_digest():
        return
    if not getattr(cur, "rowcount", 0):
        _request_cache.pop(run_id, None)
        return
    if not rewritten:
        # The guard matched and request was not written: digest unchanged.
        _request_cache[run_id] = (guard, request)
        return
    row = conn.execute("SELECT request_digest FROM chat_runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        _request_cache.pop(run_id, None)
    else:
        _request_cache[run_id] = (row["request_digest"], request)


def _compaction_row(conn, user_id, thread_id, columns="id,revision,model,messages,compaction"):
    """The thread fields compaction and meter writers read. Never SELECT *:
    retained_history alone can be megabytes, and the meter writes several
    times per tool round."""
    from . import chats

    pk = chats.resolve_thread_pk(user_id, thread_id, conn)
    if pk is None:
        return None, None
    row = conn.execute(f"SELECT {columns} FROM chat_threads WHERE id=? AND user_id=?", (pk, user_id)).fetchone()
    return pk, row


def _locked_state(conn, pk, user_id) -> dict:
    """The thread's compaction state as committed now, under its row lock: a
    writer that does not move the revision (save_pool) may have committed
    since the snapshot read."""
    from . import context_compact as ctxmod

    row = conn.execute("SELECT compaction FROM chat_threads WHERE id=? AND user_id=?" + db.for_update(conn),
                       (pk, user_id)).fetchone()
    return ctxmod.parse_state(row["compaction"] if row else None)


def _hold_revision(conn, pk, user_id, row) -> bool:
    """Row-lock the thread at the revision it was read at; False when another
    writer moved it. The read above is a plain (snapshot) read, so without this
    two compaction writers could both derive from the same state and the later
    one silently drop the other's checkpoint. Take it after any chat_runs read:
    run -> thread is the lock order finalization uses."""
    cur = conn.execute("UPDATE chat_threads SET revision=revision WHERE id=? AND user_id=? AND revision=?",
                       (pk, user_id, row["revision"]))
    return bool(cur.rowcount)


def load_compaction(user_id, thread_id):
    from . import chats, context_compact as ctxmod, context_meter

    pk = chats.resolve_thread_pk(user_id, thread_id)
    if pk is None:
        return None
    row = db.fetchone("SELECT compaction FROM chat_threads WHERE id=? AND user_id=?", (pk, user_id))
    if row is None:
        return None
    keys = row.keys() if hasattr(row, "keys") else []
    raw = row["compaction"] if "compaction" in keys else "{}"
    return ctxmod.parse_state(raw)


def save_child_meter(run_id, meter):
    """Persist occupancy on the child run's request.agent — never the parent thread."""
    if not run_id or not isinstance(meter, dict):
        return
    with chat_tx.transaction() as conn:
        row = conn.execute("SELECT id,status,request,parent_run_id FROM chat_runs WHERE id=?", (run_id,)).fetchone()
        if row is None or not row["parent_run_id"] or row["status"] not in chat_tx.ACTIVE or _leg_disowned(run_id):
            return
        try:
            req = json.loads(row["request"] or "{}")
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(req, dict):
            return
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        generation = str(agent.get("delivery_generation") or "")
        if meter.get("generation", "") != generation:
            return
        agent["meter"] = {
            "generation": generation,
            "auto_at": meter.get("auto_at"),
            "compacted": bool(meter.get("compacted")),
            "used": int(meter.get("used") or 0),
            "limit": int(meter.get("limit") or 0),
            "model": str(meter.get("model") or ""),
            "ratio": meter.get("ratio"),
            "warn": bool(meter.get("warn")),
            "auto": bool(meter.get("auto")),
            "estimated": bool(meter.get("estimated")),
            "scope": str(meter.get("scope") or "prompt"),
            "parts": meter.get("parts") if isinstance(meter.get("parts"), dict) else None,
            "calibration": meter.get("calibration") if isinstance(meter.get("calibration"), dict) else None,
            "run_id": str(run_id),
        }
        req["agent"] = agent
        conn.execute("UPDATE chat_runs SET request=?,updated_at=? WHERE id=?", (chat_tx.dumps(req), db.now(), run_id))


def save_pool(user_id, thread_id, update):
    """Replace the thread's pool record (compaction state "pool", see
    sources.pool_badge) with update(prior). Returns the new record, or None
    for a thread the user does not have."""
    from . import context_compact as ctxmod, chats

    with chat_tx.transaction() as conn:
        pk = chats.resolve_thread_pk(user_id, thread_id, conn)
        row = conn.execute("SELECT compaction FROM chat_threads WHERE id=? AND user_id=?" + db.for_update(conn),
                           (pk, user_id)).fetchone() if pk is not None else None
        if row is None:
            return None
        state = ctxmod.parse_state(row["compaction"])
        state["pool"] = update(state.get("pool"))
        conn.execute("UPDATE chat_threads SET compaction=? WHERE id=? AND user_id=?", (ctxmod.dump_state(state), pk, user_id))
        chat_tx.thread_event(conn, user_id, pk)
        return state["pool"]


def save_auto_compact(user_id, thread_id, *, auto, at):
    """Set a chat's own auto-compact choice (context_compact.auto_compact):
    auto True/False/None, at a share of the window or None. Returns the new
    (auto, at), or None for a thread the user does not have."""
    from . import context_compact as ctxmod, chats

    with chat_tx.transaction() as conn:
        pk = chats.resolve_thread_pk(user_id, thread_id, conn)
        row = conn.execute("SELECT compaction FROM chat_threads WHERE id=? AND user_id=?" + db.for_update(conn),
                           (pk, user_id)).fetchone() if pk is not None else None
        if row is None:
            return None
        state = ctxmod.parse_state(row["compaction"])
        state["auto_compact"] = auto
        state["auto_compact_at"] = ctxmod.auto_compact_at(at)
        conn.execute("UPDATE chat_threads SET compaction=? WHERE id=? AND user_id=?", (ctxmod.dump_state(state), pk, user_id))
        chat_tx.thread_event(conn, user_id, pk)
        return state["auto_compact"], state["auto_compact_at"]


def auto_compact_choice(user_id, thread_id, *, child=False):
    """(enabled, share of the window) for a run of this chat, as saved now. A
    subagent takes the account's threshold but always compacts, so it can
    finish inside its window; the assistant's thread keeps the settings."""
    from . import context_compact as ctxmod

    # Child meters need the account setting even on short runs, never the thread's history.
    fields = "t.kind,u.chat_compact_at" if child else "t.kind,t.compaction,u.chat_compact_at"
    row = db.fetchone(f"""SELECT {fields} FROM chat_threads t JOIN users u ON u.id=t.user_id
                          WHERE t.id=? AND t.user_id=?""", (thread_id, user_id))
    if row is None:
        return None, None
    account = None if row["kind"] == "assistant" else ctxmod.account_compact_at(row["chat_compact_at"])
    if child:
        return None, ctxmod.auto_compact(None, account)[1]
    return ctxmod.auto_compact(ctxmod.parse_state(row["compaction"]), account)


def forget_auto_compact(user_id):
    """The account's default was just changed: it replaces the choices made in
    single chats before it."""
    for row in db.fetchall(
        """SELECT id FROM chat_threads WHERE user_id=? AND (compaction LIKE '%"auto_compact":true%'
           OR compaction LIKE '%"auto_compact":false%' OR compaction LIKE '%"auto_compact_at":0%')""", (user_id,)):
        save_auto_compact(user_id, row["id"], auto=None, at=None)


def save_meter(user_id, thread_id, meter):
    from . import context_compact as ctxmod, chats, hosts, context_meter

    if not isinstance(meter, dict):
        return
    with chat_tx.transaction() as conn:
        pk, row = _compaction_row(conn, user_id, thread_id, "id,revision,model,compaction")
        if row is None:
            return
        keys = row.keys() if hasattr(row, "keys") else []
        state = ctxmod.parse_state(row["compaction"] if "compaction" in keys else None)
        if meter.get("scope") == "prompt" and meter.get("run_id"):
            owner = conn.execute("SELECT id FROM chat_runs WHERE id=? AND thread_id=? AND user_id=? AND parent_run_id IS NULL AND status IN ('queued','running')",
                                 (meter["run_id"], pk, user_id)).fetchone()
            if owner is None or meter.get("model") != row["model"]:
                return
            # A compaction landed since the read: writing this state back
            # would erase its checkpoint. The next meter write catches up.
            if not _hold_revision(conn, pk, user_id, row):
                return
            state = _locked_state(conn, pk, user_id)
            state["meter"] = dict(meter)
            probe = state["meter"].pop("cache_probe", None)
            if probe:
                state["cache"] = probe
            conn.execute("UPDATE chat_threads SET compaction=? WHERE id=? AND user_id=?", (ctxmod.dump_state(state), pk, user_id))
            # Compaction state is view-visible: publish so the thread watermark
            # moves, or get_thread's unchanged short-circuit serves stale data.
            chat_tx.thread_event(conn, user_id, pk)
            return
        stored = conn.execute("SELECT messages FROM chat_threads WHERE id=? AND user_id=?", (pk, user_id)).fetchone()
        messages = chats.parse_messages(stored["messages"] if stored else "[]")
        # user_id lets MariaDB find active runs by (user_id, status): by thread
        # alone it fetched the message blob of every run the thread ever had.
        run = conn.execute(
            "SELECT message_id,message,message_delta FROM chat_runs WHERE thread_id=? AND user_id=? AND parent_run_id IS NULL AND status IN ('queued','running')",
            (pk, user_id),
        ).fetchone()
        if run:
            current = chat_snapshots.message(run)
            messages = [current if msg.get("id") == run["message_id"] else msg for msg in messages]
        if not _hold_revision(conn, pk, user_id, row):
            return
        state = _locked_state(conn, pk, user_id)
        from . import chat_history
        replay, _info = chat_history.build(conn, user_id, pk, messages, state)
        state["meter"] = context_meter.standing_meter(
            chat_history.for_model(replay, row["model"]), model=row["model"],
            user_id=user_id,
            type_id=context_meter.source_type_for_model(row["model"], meter),
            override=state.get("window_override") or meter.get("limit"), prior=meter,
        )
        conn.execute(
            "UPDATE chat_threads SET compaction=? WHERE id=? AND user_id=?",
            (ctxmod.dump_state(state), pk, user_id),
        )
        chat_tx.thread_event(conn, user_id, pk)


def prepare_compact(user_id, thread_id, expected_revision, command_id, *, defer=False, run_id=None):
    from . import chats

    with chat_tx.transaction() as conn:
        fingerprint, previous = chat_tx.command(conn, user_id, command_id, ["compact", thread_id, expected_revision])
        if previous is not None:
            return previous
        columns = "id,revision" if defer else "id,revision,model,messages,compaction"
        pk, row = _compaction_row(conn, user_id, thread_id, columns)
        if row is None:
            raise chats.ChatValidationError("chat not found", 404)
        active = conn.execute(
            """SELECT id FROM chat_runs WHERE thread_id=? AND status IN ('queued','running')
               AND parent_run_id IS NULL""",
            (pk,),
        ).fetchone()
        # Tool progress moves the revision while the button press travels.
        # Only the same live root can accept a request across revisions.
        if not (defer and active and active["id"] == run_id):
            chat_tx.check_revision(row["revision"], expected_revision)
        if defer:
            if run_id and active and active["id"] != run_id:
                raise chats.ChatValidationError("a different reply is now running", 409)
            if active:
                chat_tx.remember(conn, user_id, command_id, fingerprint, {"queued": True, "idempotent": True})
            return {"run_id": active["id"] if active else None}
        if active:
            raise chats.ChatValidationError("chat already has an active run", 409)
        view = chat_views.thread_view(conn, user_id, pk)
        from . import chat_history, context_compact as ctxmod
        messages = chats.parse_messages(row["messages"])
        history, history_info = chat_history.build(conn, user_id, pk, messages, ctxmod.parse_state(row["compaction"]))
        return {"thread": view, "fingerprint": fingerprint, "idempotent": False,
                "history": history, "history_info": history_info}


def remember_compact(user_id, command_id, fingerprint, thread, *, compacted: bool):
    with chat_tx.transaction() as conn:
        chat_tx.remember(conn, user_id, command_id, fingerprint, {"thread": thread, "compacted": compacted, "idempotent": True})


def finish_compact(user_id, thread_id, checkpoint, *, command_id, fingerprint, expected_revision=None, replay=None, history_info=None):
    from . import chats, context_compact as ctxmod, hosts, context_meter

    with chat_tx.transaction() as conn:
        pk, row = _compaction_row(conn, user_id, thread_id)
        if row is None:
            raise chats.ChatValidationError("chat not found", 404)
        chat_tx.check_revision(row["revision"], expected_revision)
        if conn.execute(
            """SELECT 1 FROM chat_runs WHERE thread_id=? AND status IN ('queued','running')
               AND parent_run_id IS NULL""",
            (pk,),
        ).fetchone():
            raise chats.ChatValidationError("chat already has an active run", 409)
        # Two compactions from the same revision must not both succeed.
        if not _hold_revision(conn, pk, user_id, row):
            raise chats.ChatValidationError("revision conflict; reload the latest state", 409)
        state = _locked_state(conn, pk, user_id)
        messages = chats.parse_messages(row["messages"])
        if checkpoint.get("provider") and messages:
            # The handoff summarizes every row; an edit after them keeps it.
            checkpoint = {**checkpoint, "display_through_id": messages[-1]["id"]}
        state = ctxmod.append_checkpoint(state, checkpoint)
        from . import chat_history
        if replay is not None:
            rebuilt = ctxmod.continuation(checkpoint["summary"])
            rebuilt = chat_images.store(conn, pk, user_id, rebuilt)
            conn.execute("UPDATE chat_threads SET retained_history=? WHERE id=? AND user_id=?",
                (chat_history.envelope(messages, rebuilt, state, info=history_info), pk, user_id))
        projected, _info = chat_history.build(conn, user_id, pk, messages, state)
        model = row["model"] or ""
        meter = context_meter.standing_meter(
            chat_history.for_model(projected, model),
            user_id=user_id,
            model=model,
            type_id=context_meter.source_type_for_model(model, state.get("meter")),
            override=state.get("window_override"),
            prior=state.get("meter"),
        )
        meter["estimated"] = True
        meter["standing"] = True
        state["meter"] = meter
        ts = db.now()
        conn.execute(
            "UPDATE chat_threads SET compaction=?, revision=revision+1, updated_at=? WHERE id=? AND user_id=?",
            (ctxmod.dump_state(state), ts, pk, user_id),
        )
        view = chat_views.publish_thread_view(conn, user_id, pk)
        chat_tx.event(conn, user_id, "compaction.done", pk, (view or {}).get("compaction") or {})
        chat_tx.remember(
            conn,
            user_id,
            command_id,
            fingerprint,
            {"thread": view, "compacted": True, "idempotent": True},
        )
        return view


def undo_compact(user_id, thread_id, expected_revision=None):
    """Drop the chat's latest compaction (/undo right after it): the view and
    the replay go back to the turns its handoff replaced. The retained history
    is keyed to that checkpoint, so chat_history no longer reuses it and
    rebuilds the turns from their runs. Returns the new view."""
    from . import chat_history, chats, context_compact as ctxmod, context_meter

    with chat_tx.transaction() as conn:
        pk, row = _compaction_row(conn, user_id, thread_id)
        if row is None:
            raise chats.ChatValidationError("chat not found", 404)
        chat_tx.check_revision(row["revision"], expected_revision)
        if conn.execute(
            """SELECT 1 FROM chat_runs WHERE thread_id=? AND status IN ('queued','running')
               AND parent_run_id IS NULL""",
            (pk,),
        ).fetchone():
            raise chats.ChatValidationError("chat already has an active run", 409)
        if not _hold_revision(conn, pk, user_id, row):
            raise chats.ChatValidationError("revision conflict; reload the latest state", 409)
        state = _locked_state(conn, pk, user_id)
        if not state["checkpoints"]:
            raise chats.ChatValidationError("nothing to undo: this chat is not compacted", 409)
        state["checkpoints"] = state["checkpoints"][:-1]
        messages = chats.parse_messages(row["messages"])
        projected, _info = chat_history.build(conn, user_id, pk, messages, state)
        model = row["model"] or ""
        meter = context_meter.standing_meter(
            chat_history.for_model(projected, model),
            user_id=user_id,
            model=model,
            type_id=context_meter.source_type_for_model(model, state.get("meter")),
            override=state.get("window_override"),
            prior=state.get("meter"),
        )
        meter["estimated"] = True
        meter["standing"] = True
        state["meter"] = meter
        state["cache"] = None
        conn.execute(
            "UPDATE chat_threads SET compaction=?, revision=revision+1, updated_at=? WHERE id=? AND user_id=?",
            (ctxmod.dump_state(state), db.now(), pk, user_id),
        )
        view = chat_views.publish_thread_view(conn, user_id, pk)
        chat_tx.event(conn, user_id, "compaction.updated", pk, (view or {}).get("compaction") or {})
        return view


def _store_compaction(conn, user_id, pk, checkpoint, meter):
    from . import context_compact as ctxmod

    state = _locked_state(conn, pk, user_id)
    if checkpoint and checkpoint.get("id") and any(item.get("id") == checkpoint["id"] for item in state["checkpoints"]):
        return  # An earlier attempt committed but its caller saw an error.
    if checkpoint:
        state = ctxmod.append_checkpoint(state, checkpoint)
    if meter:
        state["meter"] = meter
    ts = db.now()
    conn.execute(
        "UPDATE chat_threads SET compaction=?, revision=revision+1, updated_at=? WHERE id=? AND user_id=?",
        (ctxmod.dump_state(state), ts, pk, user_id),
    )
    view = chat_views.publish_thread_view(conn, user_id, pk)
    chat_tx.event(conn, user_id, "compaction.done", pk, (view or {}).get("compaction") or {})
    return view


def apply_compaction_checkpoint(user_id, thread_id, checkpoint, *, meter=None, run_id=None):
    from . import chats

    attempts = 5
    for attempt in range(attempts):
        if attempt:
            # A live run keeps moving the revision; an immediate retry meets
            # the same writer. Blocking: callers run this off the event loop.
            time.sleep(random.uniform(0.05, 0.2) * attempt)
        with chat_tx.transaction() as conn:
            pk, row = _compaction_row(conn, user_id, thread_id)
            if row is None:
                raise chats.ChatValidationError("chat not found", 404)
            if run_id:
                # A turn's handoff summarizes up to that turn's reply row; an
                # Undo, Retry or Edit after it keeps the handoff.
                owner = conn.execute(
                    "SELECT message_id,status FROM chat_runs WHERE id=? AND thread_id=? AND parent_run_id IS NULL",
                    (run_id, pk),
                ).fetchone()
                if owner is None or owner["status"] not in chat_tx.ACTIVE or _leg_disowned(run_id):
                    return
                if checkpoint and checkpoint.get("provider"):
                    checkpoint = {**checkpoint, "display_through_id": str(owner["message_id"])}
            # Moved since the read: retry from a fresh snapshot rather than
            # writing back state that lacks the other writer's change.
            if not _hold_revision(conn, pk, user_id, row):
                if attempt == attempts - 1:
                    raise chats.ChatValidationError("revision conflict; reload the latest state", 409)
                continue
            return _store_compaction(conn, user_id, pk, checkpoint, meter)


def save_provider_messages(run_id, messages):
    save_turn_progress(run_id, messages)


def read_file_image(user_id, run_id: str, event_id: str):
    """Return normalized pixels from this user's saved run, never from a host path."""
    import base64
    import binascii

    if not all(re.fullmatch(r"[A-Za-z0-9_-]{1,80}", value or "") for value in (run_id, event_id)):
        return None
    row = db.fetchone("SELECT provider_messages FROM chat_runs WHERE id=? AND user_id=?", (run_id, user_id))
    if not row:
        return None
    try:
        messages = json.loads(row["provider_messages"] or "[]")
    except (TypeError, ValueError):
        return None
    for message in reversed(messages if isinstance(messages, list) else []):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        parts = message.get("content")
        if not isinstance(parts, list):
            continue
        for index, part in enumerate(parts[:-1]):
            if not isinstance(part, dict) or part.get("type") != "text":
                continue
            text = part.get("text")
            if not isinstance(text, str) or not text.startswith("[Fuse: untrusted read_file image output,"):
                continue
            try:
                label = json.loads(text.split("\n", 1)[1])
            except (IndexError, TypeError, ValueError):
                continue
            if not isinstance(label, dict) or label.get("event_id") != event_id:
                continue
            image = parts[index + 1]
            if not isinstance(image, dict) or image.get("type") != "image_url":
                continue
            image_url = image.get("image_url")
            url = chat_images.resolve(user_id, image_url.get("url") if isinstance(image_url, dict) else None)
            if not isinstance(url, str) or len(url) > 7 * 1024 * 1024:
                continue
            header, separator, data = url.partition(",")
            if not separator or header not in ("data:image/png;base64", "data:image/jpeg;base64", "data:image/webp;base64"):
                continue
            try:
                pixels = base64.b64decode(data, validate=True)
            except (ValueError, binascii.Error):
                continue
            if 0 < len(pixels) <= 5 * 1024 * 1024:
                return header[5:].split(";", 1)[0], pixels
    return None


# A save that extends the stored transcript writes only the rows after its
# base until they pass an eighth of it (at least 64 KiB); then one base
# rewrite costs less than resending the growing tail on every later save.
TAIL_MIN_CHARS = 64 * 1024


_EMPTY_DIGEST = hashlib.md5(b"[]").hexdigest()


def _provider_state_columns(conn) -> str:
    if db.provider_split(conn) and "provider_tail_digest" in _run_columns():
        # Stored digests (scripts/sql/2026-11-20-run-sweeps.sql): no hashing
        # of the multi-MB virtual provider_messages inside the write lock.
        return ",provider_base_chars AS base_len,provider_base_digest AS base_digest,provider_tail_digest AS tail_digest"
    columns = f",{db.md5_of(conn, 'provider_messages')} AS provider_digest"
    if db.provider_split(conn):
        columns += ",CHAR_LENGTH(provider_base) AS base_len,MD5(provider_base) AS base_digest"
    return columns


def _provider_stored(row, payload, digest) -> bool:
    """Whether payload is the stored provider_messages, told from the base and
    tail digests along the virtual column's CASE."""
    if "tail_digest" not in row.keys():
        return row["provider_digest"] == digest
    base, tail = row["base_digest"], row["tail_digest"]
    if tail is None:
        return base == digest
    if base is None or base == _EMPTY_DIGEST:
        return tail == digest
    if tail == _EMPTY_DIGEST:
        return base == digest
    base_len = row["base_len"] or 0
    return (base_len > 2 and len(payload) > base_len and payload[base_len - 1] == ","
            and hashlib.md5(("[" + payload[base_len:]).encode("ascii")).hexdigest() == tail
            and hashlib.md5((payload[:base_len - 1] + "]").encode("ascii")).hexdigest() == base)


def _provider_changes(conn, row, payload, digest) -> dict:
    """Columns that store a new provider transcript: none when it is the
    stored one; with the split layout only the rows after the base while the
    transcript extends it. MariaDB rewrites a changed LONGTEXT whole, so
    rewriting a megabyte transcript to append one tool result cost a megabyte
    of redo and page writes, twice a tool round."""
    if _provider_stored(row, payload, digest):
        return {}
    if not db.provider_split(conn):
        return {"provider_messages": payload}
    base_len = row["base_len"] or 0
    # dumps() is compact ASCII: a list extending the base serializes as the
    # base without its "]", then "," and the new rows.
    if (base_len > 2 and len(payload) > base_len and payload[base_len - 1] == ","
            and hashlib.md5((payload[:base_len - 1] + "]").encode("ascii")).hexdigest() == row["base_digest"]):
        tail = "[" + payload[base_len:]
        if len(tail) <= max(TAIL_MIN_CHARS, base_len // 8):
            return {"provider_tail": tail}
    return {"provider_base": payload, "provider_tail": None}


def save_turn_progress(run_id, messages, loaded_tools=None, extra=None):
    """Persist the provider transcript (and optional loaded catalog) without a WS event.

    Cheap: one UPDATE, no chat_events row. Call after each completed tool and after
    the assistant tool_calls for a round are known.
    """
    if not isinstance(messages, list):
        return
    # This is recovery/context state, not a UI preview. Only explicit runtime
    # compaction may shorten it; storage tail limits silently lost history.
    # Large images are stored once per thread (chat_images), not rewritten
    # inline on every save.
    messages, images = chat_images.canonical(messages)
    payload = chat_tx.dumps(messages, sort_keys=False)
    digest = hashlib.md5(payload.encode("ascii")).hexdigest()
    scan = payload
    tools_json = None
    if loaded_tools is not None:
        if not isinstance(loaded_tools, list):
            loaded_tools = []
        tools_json = chat_tx.dumps([str(name)[:64] for name in loaded_tools[:64] if isinstance(name, str)])
    extra = extra if isinstance(extra, dict) else {}
    prompt = extra.get("prompt_snapshot")
    prompt_json = chat_tx.dumps(prompt, sort_keys=False) if isinstance(prompt, dict) else None
    request_col = request_column()  # may look the schema up: not inside the transaction
    with chat_tx.transaction() as conn:
        row = conn.execute(
            f"SELECT id,status,{request_col},user_id,thread_id,loaded_tools{_provider_state_columns(conn)} FROM chat_runs WHERE id=?",
            (run_id,),
        ).fetchone()
        # Checked under the row lock: a worker that lost the row (abort, then
        # a resume requeued it) must not replace the new leg's transcript,
        # resume note included.
        if row is None or row["status"] not in chat_tx.ACTIVE or _leg_disowned(run_id):
            return
        raw_request = request_text(conn, run_id, row)
        chat_images.save(conn, row["thread_id"], row["user_id"], images)
        # Written back below: a request from before image references sheds
        # its inline copies on its first save.
        req = chat_images.store_request(conn, row["thread_id"], row["user_id"], json.loads(raw_request))
        if messages:
            # provider_messages now holds this leg's transcript, and every
            # reader takes it over request.messages (requeues rebuild them
            # from it; finishing a root run drops them anyway). Keeping the
            # copy made each heartbeat, counter or queue update rewrite the
            # whole replayed history, megabytes per tool round.
            req.pop("messages", None)
        agent = req.get("agent") if isinstance(req.get("agent"), dict) else {}
        receipt_ids = extra.get("command_delivery_ids") or []
        changes = {}
        if prompt_json is not None:
            chat_snapshots.save_prompt(req, prompt_json, changes)
        from . import command_jobs as command_jobs_mod
        from . import monitor as monitor_mod

        confirmed = []
        for ident in receipt_ids:
            ident = str(ident or "")
            parsed = monitor_mod.parse_event_receipt(ident)
            if parsed:
                job_id, seq = parsed
                if chat_tx._json_needle(f'<monitor_event id="{job_id}" seq="{seq}"') in scan:
                    confirmed.append(ident)
            elif (
                chat_tx._json_needle(f'<command_result id="{ident}"') in scan
                or chat_tx._json_needle(f'<monitor_result id="{ident}"') in scan
            ):
                confirmed.append(ident)
        if confirmed:
            command_jobs_mod.mark_delivered(confirmed, conn=conn, user_id=row["user_id"], thread_id=row["thread_id"])
        if tools_json is not None:
            agent["loaded_tools"] = json.loads(tools_json)
        if extra.get("allowed_urls") is not None:
            agent["allowed_urls"] = [str(u)[:2000] for u in extra["allowed_urls"] if isinstance(u, str)][:64]
        if extra.get("search_queries") is not None:
            try:
                agent["search_queries"] = max(0, int(extra["search_queries"]))
            except (TypeError, ValueError):
                pass
        if extra.get("fetches") is not None:
            try:
                agent["fetches"] = max(0, int(extra["fetches"]))
            except (TypeError, ValueError):
                pass
        if extra.get("fetch_attempts") is not None:
            try:
                agent["fetch_attempts"] = max(0, int(extra["fetch_attempts"]))
            except (TypeError, ValueError):
                pass
        if extra.get("workspace_results"):
            agent["workspace_results"] = extra["workspace_results"][-8:]
        if extra.get("assistant_returns") and not agent.get("assistant_returns"):
            # Like command receipts, acknowledge only alongside durable replay.
            delivered = [key for key in extra["assistant_returns"] if chat_tx._json_needle(key) in scan]
            if delivered:
                agent["assistant_tainted"] = True
                agent["assistant_returns"] = delivered
                for key in delivered:
                    conn.execute("INSERT OR IGNORE INTO attention_acks(user_id,ack,created_at) VALUES(?,?,?)",
                                 (row["user_id"], key, db.now()))
        if extra.get("trace_round") is not None:
            try:
                # Monotonic: a resume must never hand out a trace id again.
                agent["trace_round"] = max(int(agent.get("trace_round") or 0), int(extra["trace_round"]))
            except (TypeError, ValueError):
                pass
        delivered_children: list[str] = []
        delivered_generations = {}
        pending_steers = agent.get("pending_steers")
        if isinstance(pending_steers, list) and pending_steers:
            # Cleared in the same transaction that persists the transcript:
            # acknowledgment and durable delivery are atomic.
            agent["pending_steers"] = [
                item for item in pending_steers
                if not (isinstance(item, dict) and chat_tx._json_needle(f"(steer:{item.get('id')})") in scan)
            ]
            if len(agent["pending_steers"]) < len(pending_steers):
                agent["steer_continuations"] = 0
        pending_results = agent.get("pending_child_results")
        if isinstance(pending_results, list) and pending_results:
            kept = []
            for item in pending_results:
                if isinstance(item, dict):
                    text = str(item.get("text") or "")
                    if text and chat_tx._json_needle(text) in scan:
                        delivered_children.append(str(item.get("id") or ""))
                        delivered_generations[str(item.get("id") or "")] = str(item.get("generation") or "")
                    else:
                        kept.append(item)
                else:
                    kept.append(item)
            agent["pending_child_results"] = kept
            kept_ids = {
                str(item.get("id") or "") for item in kept if isinstance(item, dict)
            }
            delivered_children = [cid for cid in delivered_children if cid and cid not in kept_ids]
        pending_followups = agent.get("pending_followups")
        if isinstance(pending_followups, list) and pending_followups:
            agent["pending_followups"] = [
                item for item in pending_followups
                if chat_views.followup_text(item) and not chat_views._followup_delivered(item, scan)
            ]
        req["agent"] = agent
        # The runtime saves at every tool boundary and most saves repeat the
        # previous transcript: send only what changed. Each repeat was a
        # multi-MB statement to transfer, parse and digest.
        changes.update(_provider_changes(conn, row, payload, digest))
        if tools_json is not None and tools_json != row["loaded_tools"]:
            changes["loaded_tools"] = tools_json
        stored_request = chat_tx.dumps(req)
        if stored_request != raw_request:
            changes["request"] = stored_request
            remember_request_text(run_id, stored_request)
        changes["updated_at"] = db.now()
        conn.execute(
            f"UPDATE chat_runs SET {', '.join(f'{column}=?' for column in changes)} WHERE id=?",
            (*changes.values(), run_id),
        )
        if extra.get("pending_compaction"):
            checkpoint, meter = extra["pending_compaction"]
            owner = conn.execute("SELECT message_id FROM chat_runs WHERE id=? AND parent_run_id IS NULL", (run_id,)).fetchone()
            if owner:
                if checkpoint.get("provider"):
                    checkpoint = {**checkpoint, "display_through_id": str(owner["message_id"])}
                _store_compaction(conn, row["user_id"], row["thread_id"], checkpoint, meter)
        for cid in delivered_children:
            if not cid:
                continue
            crow = conn.execute("SELECT user_id,thread_id,status,request FROM chat_runs WHERE id=?", (cid,)).fetchone()
            if crow is None or crow["status"] not in chat_tx.TERMINAL:
                # A re-spawned child (new leg in flight) keeps wake_sent=0;
                # that leg owes a fresh report and must still wake the thread.
                continue
            try:
                creq = json.loads(crow["request"])
            except (json.JSONDecodeError, TypeError):
                continue
            if not isinstance(creq, dict):
                continue
            cagent = creq.get("agent") if isinstance(creq.get("agent"), dict) else {}
            if str(cagent.get("delivery_generation") or "") != delivered_generations.get(cid, ""):
                continue
            if cagent.get("wake_sent"):
                continue
            cagent["wake_sent"] = True
            creq["agent"] = cagent
            conn.execute("UPDATE chat_runs SET request=? WHERE id=?", (chat_tx.dumps(creq), cid))
            # Open agent rows drop "Report pending delivery" now, not on the
            # next unrelated refresh.
            chat_tx.event(conn, crow["user_id"], "agent.delivered", crow["thread_id"],
                          {"run_id": cid, "child_id": cid, "status": crow["status"], "wake_state": "delivered"})
