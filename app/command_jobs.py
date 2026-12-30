"""Supervised shell command jobs: lifecycle, persistence, completion delivery.

Every run_terminal_command becomes a job. Foreground calls wait a short window
for completion, then hand off a running job id; background:true returns the id
immediately. Terminal results are delivered to the owning run through the same
mechanism as background subagent results (pending_child_results while the owner
is generating, thread-scoped wake injection while it is idle). Thread-scoped
delivery is the main agent's: a subagent's job goes only to that subagent,
and is settled undelivered if the subagent has already finished.

Monitor jobs are thread-owned background watches: stdout (or WebSocket text)
is split into 200ms line batches and delivered as <monitor_event> envelopes
while running; stderr is retained and never emitted as events. Stop of the
spawning turn does not cancel them.

A background command or monitor on a connector machine outlives this process:
the connector runs it under the job's id and queues its output while Fuse is
away. detach() lets go of those jobs at shutdown and recover() waits for them
at boot; what a job needs beyond its columns is in resume_state. Every other
running job (SSH, WebSocket, run_code, foreground) ends with the process.
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from . import db, monitor as monitor_mod
from .async_work import durable_call

logger = logging.getLogger(__name__)

TERMINAL = ("completed", "timed_out", "cancelled", "interrupted", "lost")
JOB_CAP = 512
WS_MONITOR_CAP = 8
# Per-user shares of the server-wide caps: one account cannot starve the rest.
JOB_USER_CAP = 16
WS_MONITOR_USER_CAP = 2
WAKE_COMMAND_LIMIT = 4
WAKE_MONITOR_LIMIT = 4
OUT_TAIL_CHARS = 16_000
# The first error of a build or test run is usually near the top; keep the
# start of the output as well as the rolling tail (in memory only).
OUT_HEAD_CHARS = 4_000
RESULT_CHARS = 6_000
# Foreground: a command with no timeout gets 2 minutes and may ask for up to
# 10. Reaching it moves the command to the background instead of killing it
# (a command that is only `sleep` is killed). Background: 30 minutes from the
# moment it enters the background, or the requested timeout, up to 2 hours.
FOREGROUND_DEFAULT_MS = 120_000
FOREGROUND_MAX_MS = 600_000
BACKGROUND_DEFAULT_MS = 1_800_000
BACKGROUND_MAX_MS = 7_200_000
# Kept for callers that still ask for "the" command deadline.
DEFAULT_TIMEOUT_MS = FOREGROUND_DEFAULT_MS
MAX_TIMEOUT_MS = BACKGROUND_MAX_MS
# Past the deadline, how long the supervisor still waits for the runner's
# terminal result (connectors return their buffered output right after their
# deadline kill; the agent-call itself allows timeout_ms + 10s).
_RUNNER_GRACE_S = 12.0
# Once its connector is back after a restart, how long a job whose time ran out
# meanwhile has to bring a result that was waiting there. shortcut: a moved
# command that is still running gets these seconds too; only its result tells.
_COLLECT_S = 5.0
USER_STOPPED = "Stopped by the user"
# At shutdown, how long saving the jobs left on connectors may take.
DETACH_S = 3.0
# Room for a partial line, a full batch and unreceipted events even with JSON Unicode escapes.
MAX_RESUME_CHARS = 4 * 1024 * 1024

_live: dict[str, dict] = {}
_schema_ready = False


class CommandTimedOut(Exception):
    """Raised by executors when the execution deadline expires."""

    def __init__(self, *, termination_confirmed=False):
        self.termination_confirmed = termination_confirmed


def ensure_schema() -> None:
    global _schema_ready
    if _schema_ready:
        return
    with db.tx() as conn:
        create_schema(conn)
    _schema_ready = True


def create_schema(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS command_jobs (
            id TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            host_id INTEGER NOT NULL,
            host TEXT NOT NULL DEFAULT '',
            thread_id INTEGER,
            run_id TEXT,
            command TEXT NOT NULL,
            cwd TEXT NOT NULL DEFAULT '',
            background INTEGER NOT NULL DEFAULT 0,
            timeout_ms INTEGER NOT NULL,
            status TEXT NOT NULL,
            exit_code INTEGER,
            error TEXT NOT NULL DEFAULT '',
            out TEXT NOT NULL DEFAULT '',
            out_bytes INTEGER NOT NULL DEFAULT 0,
            duration_ms INTEGER,
            notify INTEGER NOT NULL DEFAULT 0,
            delivered INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            started_at TEXT,
            finished_at TEXT
        )"""
    )
    columns = {row[1] for row in conn.execute("PRAGMA table_info(command_jobs)")}
    for name, declaration in (
        ("out_chars", "INTEGER"),
        ("output_incomplete", "INTEGER NOT NULL DEFAULT 0"),
        ("termination_confirmed", "INTEGER"),
        ("kind", "TEXT NOT NULL DEFAULT 'command'"),
        ("source", "TEXT NOT NULL DEFAULT ''"),
        ("url", "TEXT NOT NULL DEFAULT ''"),
        ("pattern", "TEXT NOT NULL DEFAULT ''"),
        ("event_count", "INTEGER NOT NULL DEFAULT 0"),
        ("max_events", "INTEGER NOT NULL DEFAULT 1"),
        ("delivered_event_seq", "INTEGER NOT NULL DEFAULT 0"),
        ("description", "TEXT NOT NULL DEFAULT ''"),
        ("resume_state", "TEXT"),
    ):
        if name not in columns:
            conn.execute(f"ALTER TABLE command_jobs ADD COLUMN {name} {declaration}")
    # Every thread list row checks its live background jobs; without this
    # each row scanned the whole table (seconds for a few hundred threads).
    conn.execute("CREATE INDEX IF NOT EXISTS command_jobs_thread ON command_jobs (thread_id)")


def recover() -> None:
    """Startup honesty pass: executors died with the process; never claim running.

    A job its connector may still hold is waited for instead (_adopt). Runs
    before the chat runs are recovered: a Stop saved before the restart then
    finds the job it has to end."""
    ensure_schema()
    rows = [dict(row) for row in db.fetchall(
        "SELECT * FROM command_jobs WHERE finished_at IS NULL AND status IN ('running','cancelling')"
    )]
    agents = {row["id"] for row in db.fetchall("SELECT id FROM user_hosts WHERE auth_type='agent' AND disabled=0")} if rows else set()
    for row in rows:
        if row["host_id"] not in agents or not row["background"] or row["kind"] == "code" or row["source"] == "ws":
            continue
        if row["status"] == "cancelling":
            # The cancel may never have reached the connector.
            from . import agent_hub

            agent_hub._remember_cancel((int(row["user_id"]), int(row["host_id"])), row["id"])
        elif row["notify"]:
            try:
                _adopt(row)
            except Exception:
                logger.exception("Could not take up command job %s again", row["id"])
    kept = [row["id"] for row in rows if row["id"] in _live]
    marks = f" AND id NOT IN ({','.join('?' for _ in kept)})" if kept else ""
    with db.tx() as conn:
        conn.execute(
            "UPDATE command_jobs SET status='interrupted', error='service restarted',"
            " termination_confirmed=0, output_incomplete=1, finished_at=?"
            f" WHERE finished_at IS NULL AND status IN ('running','cancelling'){marks}",
            (db.now(), *kept),
        )
    since = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for row in db.fetchall(
        "SELECT * FROM command_jobs WHERE finished_at>=? AND resume_state IS NOT NULL"
        " AND status IN ('completed','timed_out','cancelled','interrupted','lost')", (since,)
    ):
        # A watch that ended before its last events were delivered. A join may
        # have taken its result already: that is no receipt for them.
        state = _load_state(row)
        if row["id"] not in _live and (events := state["events"]):
            _live[row["id"]] = rec = dict(row)
            rec["child_owner"] = state["child_owner"]
            _restore_events(rec, events)
    _requeue_results()


def _load_state(row) -> dict:
    """resume_state, every field present and of its type: a boot must not fail
    on what a row holds."""
    try:
        text = row["resume_state"] or "{}"
        raw = json.loads(text) if len(text) <= MAX_RESUME_CHARS else None
    except (TypeError, ValueError, RecursionError):
        raw = None
    if not isinstance(raw, dict):
        logger.warning("Cannot read resume state for job %s; pending output may be incomplete",
                       row["id"] if "id" in row.keys() else "unknown")
        raw = {}
    lines, events = raw.get("lines"), raw.get("events")
    blank = {"head": "", "err": "", "err_live": "", "stderr": "", "stderr_len": 0, "seq": 0, "moved": False,
             "child_owner": False}
    return {
        **{key: raw[key] if type(raw.get(key)) is type(value) else value for key, value in blank.items()},
        "events": [{"seq": item["seq"], "envelope": item["envelope"]}
                   for item in (events[-monitor_mod.MAX_PENDING_EVENTS:] if isinstance(events, list) else [])
                   if isinstance(item, dict) and type(item.get("seq")) is int and isinstance(item.get("envelope"), str)],
        "lines": monitor_mod.LineBatcher.checked(lines) if isinstance(lines, dict) else {},
    }


def _merge_events(row, unsaved: tuple) -> dict:
    """Under the job row lock, append only the writer's missing suffix. Every
    save includes the whole suffix, so seq covers even an event that has since
    been receipted and removed, including after an uncertain commit."""
    state = _load_state(row)
    if not unsaved or row["status"] in TERMINAL:
        return state  # An already committed finish dropped the sequence watermark.
    missed = [{"seq": seq, "envelope": text} for text, seq, _ in unsaved if seq > state["seq"]]
    if missed:
        # The first batch after a restart holds the lines saved at it.
        state.update(seq=missed[-1]["seq"], events=(state["events"] + missed)[-monitor_mod.MAX_PENDING_EVENTS:], lines={})
    return state


def _restore_events(rec: dict, events: list[dict]) -> None:
    """Events no receipt had taken. Saved before they were queued: the process
    may have ended in between, so a live run is given them again. A finished
    one takes none; the thread's wake does."""
    rec["queued_events" if rec.get("run_id") else "pending_events"] = events
    if rec.get("run_id"):
        for item in events:
            _queue_again(rec["run_id"], item["envelope"], monitor_mod.event_receipt_id(rec["id"], item["seq"]))


def _adopt(row: dict) -> None:
    """Supervise a job an earlier process started, from what its row holds.
    The command is never sent again: agent_hub.attach waits for the connector."""
    from . import workspace

    state = _load_state(row)
    elapsed = row_elapsed_ms(row) or 0
    held = {
        "adopted": True, "notify": True, "started": time.monotonic() - elapsed / 1000,
        "child_owner": state["child_owner"],
        "out": str(row["out"] or ""), "out_head": state["head"], "out_bytes": int(row["out_bytes"] or 0),
        "out_chars": int(row["out_chars"] or 0), "err": state["err"], "err_live": state["err_live"],
        # Output on its way when the last process ended is gone.
        "output_incomplete": True,
        "event_count": int(row["event_count"] or 0), "delivered_event_seq": int(row["delivered_event_seq"] or 0),
        "event_seq": max(state["seq"], int(row["delivered_event_seq"] or 0)), "_held_lines": state["lines"],
    }
    if state["moved"]:
        held["background_deadline"] = held["started"] + int(row["timeout_ms"]) / 1000
    if state["lines"]:
        # Taken up once: after a crash, a half line would join output it does
        # not belong to. Whole lines stay until their event is saved.
        kept = {key: value for key, value in state["lines"].items() if key in ("pending", "overflow", "skipped")}
        db.execute("UPDATE command_jobs SET resume_state=? WHERE id=?", (json.dumps({**state, "lines": kept}), row["id"]))
    rec = _start_rec(
        runner=workspace.attach_runner(row, state), job_id=row["id"], user_id=row["user_id"], host_id=row["host_id"],
        host=row["host"], thread_id=row["thread_id"], run_id=row["run_id"], command=row["command"], cwd=row["cwd"],
        background=True, timeout_ms=row["timeout_ms"], kind=row["kind"], source=row["source"], url=row["url"],
        pattern=row["pattern"], max_events=row["max_events"], description=row["description"],
    )
    rec.update(held)
    if _is_monitor(rec) and rec["event_count"] >= rec["max_events"]:
        # Its last event was saved, its end was not. Cancelled once it waits,
        # so the connector is told as well.
        rec["_max_events_hit"] = True
        asyncio.get_running_loop().call_soon(rec["task"].cancel)
    _restore_events(rec, state["events"])


def _queue_again(run_id: str, envelope: str, child_id: str) -> None:
    from . import chat_store

    try:
        chat_store.queue_child_result(str(run_id), envelope, child_id=child_id)
    except Exception:
        logger.exception("Queueing %s again failed", child_id)


def _requeue_results() -> None:
    """Queue the results live subagents were still owed. The process may have
    ended between saving a result and queueing it, and only the subagent's own
    queue delivers it (the thread's envelopes are the main agent's)."""
    for row in db.fetchall(
        "SELECT j.* FROM command_jobs j JOIN chat_runs r ON r.id=j.run_id"
        " WHERE j.notify=1 AND j.delivered=0"
        " AND j.status IN ('completed','timed_out','cancelled','interrupted','lost')"
        " AND r.parent_run_id IS NOT NULL AND r.status IN ('queued','running')"
    ):
        # As _deliver: the agent's own kill was its answer.
        if row["status"] != "cancelled" or row["kind"] == "monitor" or row["error"].startswith(USER_STOPPED):
            _queue_again(row["run_id"], notification(dict(row)), row["id"])


async def detach() -> None:
    """Shutdown: leave background jobs running on their connectors, for the
    next process to recover."""
    from . import agent_hub

    mine = {rec["id"]: rec["task"] for rec in list(_live.values())
            if rec.get("connector") and rec.get("background") and rec.get("notify") and rec.get("status") == "running"}
    tasks = [mine[job_id] for job_id in agent_hub.release(mine)]
    if tasks:
        await asyncio.wait(tasks, timeout=DETACH_S)


def _save_detached(rec: dict) -> None:
    ensure_schema()
    with db.tx() as conn:
        row = conn.execute("SELECT status,resume_state FROM command_jobs WHERE id=? FOR UPDATE", (rec["id"],)).fetchone()
        if row is None or row["status"] != "running":
            return
        stderr, stderr_len = rec.get("_stderr") or ("", 0)
        state = {
            **_merge_events(row, rec.get("_unsaved_events", ())),
            "head": rec.get("out_head") or "", "err": rec.get("err") or "",
            "err_live": rec.get("err_live") or "", "stderr": stderr, "stderr_len": stderr_len, "seq": int(rec.get("event_seq") or 0),
            "lines": rec.get("_held_lines") or {}, "moved": rec.get("background_deadline") is not None,
        }
        conn.execute(
            "UPDATE command_jobs SET `out`=?, out_bytes=?, out_chars=?, event_count=?, resume_state=? WHERE id=?",
            ((rec.get("out") or "").encode("utf-8", "replace").decode("utf-8"), int(rec.get("out_bytes") or 0),
             int(rec.get("out_chars") or 0), rec["event_count"], json.dumps(state), rec["id"]),
        )


def _prune() -> None:
    if len(_live) < JOB_CAP:
        return
    # Keep the only copy of an unsaved result and the delivery barrier a join needs.
    done = [k for k, v in _live.items() if v.get("status") in TERMINAL and not v.get("unpersisted")
            and not v.get("pending_events") and not v.get("queued_events")
            and (v.get("future") is None or v["future"].done())]
    for key in done[: max(1, len(_live) - JOB_CAP + 1)]:
        _live.pop(key, None)


# out and out_chars move together under this lock: the job list reads both
# from another thread to send only output a page does not hold yet.
_out_lock = threading.Lock()


def _append_out(rec: dict, text: str) -> None:
    if not text:
        return
    rec["out_bytes"] = int(rec.get("out_bytes") or 0) + len(text.encode("utf-8"))
    with _out_lock:
        seen = int(rec.get("out_chars") or 0)
        if seen < OUT_HEAD_CHARS:
            rec["out_head"] = (rec.get("out_head") or "") + text[: OUT_HEAD_CHARS - seen]
        rec["out_chars"] = seen + len(text)
        # Retain a true rolling tail: the newest text always lands in the buffer,
        # trimmed from the front once it passes the cap.
        buf = (rec.get("out") or "") + text
        rec["out"] = buf if len(buf) <= OUT_TAIL_CHARS else buf[-OUT_TAIL_CHARS:]
    rec["last_out"] = time.monotonic()


def _append_err(rec: dict, text: str) -> None:
    if not text:
        return
    buf = (rec.get("err") or "") + text
    rec["err"] = buf if len(buf) <= monitor_mod.ERR_TAIL_CHARS else buf[-monitor_mod.ERR_TAIL_CHARS:]


def _append_err_live(rec: dict, text: str) -> None:
    # Display only: a connector's stderr while the command runs. Its result
    # merges the same text into out at exit.
    buf = (rec.get("err_live") or "") + text
    rec["err_live"] = buf[-OUT_TAIL_CHARS:]
    rec["err_live_chars"] = int(rec.get("err_live_chars") or 0) + len(text)


def elapsed_ms(rec: dict) -> int:
    return int((time.monotonic() - rec["started"]) * 1000)


def row_start_ms(row) -> int | None:
    """Wall-clock start of a persisted job, epoch ms.

    A reload rebuilds the command row from the database, where the live
    elapsed_ms (a monotonic delta) was never stored, so the ticking clock
    started over. started_at is written when the process starts."""
    try:
        keys = set(row.keys())
    except AttributeError:
        keys = set(row)
    stamp = str((row["started_at"] if "started_at" in keys else "") or (row["created_at"] if "created_at" in keys else "") or "")
    if not stamp:
        return None
    try:
        dt = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def row_elapsed_ms(row) -> int | None:
    started = row_start_ms(row)
    if started is None:
        return None
    return max(0, int(datetime.now(timezone.utc).timestamp() * 1000) - started)


# Slots admitted by launch_async but not yet in _live (its INSERT awaits):
# counted by _admit so concurrent launches cannot all pass the same last slot.
_reserved: dict[str, dict] = {}


def _admit(kind: str, host_id: int, source: str, user_id: int) -> None:
    """In-memory admission caps. Raises ValueError when a cap is hit."""
    _prune()
    running = [v for v in (*_live.values(), *_reserved.values()) if v.get("status") not in TERMINAL]
    mine = [v for v in running if v.get("user_id") == int(user_id)]
    if len(running) >= JOB_CAP:
        raise ValueError("too many running commands")
    if len(mine) >= JOB_USER_CAP:
        raise ValueError(
            f"too many running commands for this user (limit {JOB_USER_CAP}); "
            "kill_command one or wait for one to finish"
        )
    if source == "ws":
        if sum(1 for v in running if v.get("source") == "ws") >= WS_MONITOR_CAP:
            raise ValueError("too many running websocket monitors")
        if sum(1 for v in mine if v.get("source") == "ws") >= WS_MONITOR_USER_CAP:
            raise ValueError(
                f"too many running websocket monitors for this user (limit {WS_MONITOR_USER_CAP}); "
                "kill_command one or wait for one to finish"
            )


def clean_description(value) -> str:
    """The model's short label for a command: shown to the user, never run."""
    label, _ = monitor_mod.split_description(value)
    text = " ".join(label.split())
    return "".join(ch for ch in text if ch.isprintable())[:200]


def _label_fields(rec: dict) -> dict:
    description = clean_description(rec.get("description"))
    return {"description": description} if description else {}


def _abandon_launch(job_id: str) -> None:
    with db.tx() as conn:
        conn.execute(
            "UPDATE command_jobs SET status='cancelled', error='cancelled before start', finished_at=?,"
            " termination_confirmed=CASE WHEN kind='code' THEN 0 ELSE 1 END, notify=0 WHERE id=? AND status='running'",
            (db.now(), job_id),
        )


def _insert_job_row(
    *, job_id: str, user_id: int, host_id: int, host: str, thread_id, run_id,
    command: str, cwd: str, background: bool, timeout_ms: int, now: str,
    kind: str, source: str, url: str, pattern: str, max_events: int, description: str = "",
) -> bool:
    with db.tx() as conn:
        child_owner = bool(run_id and conn.execute(
            "SELECT id FROM chat_runs WHERE id=? AND parent_run_id IS NOT NULL", (run_id,),
        ).fetchone())
        conn.execute(
            "INSERT INTO command_jobs (id,user_id,host_id,host,thread_id,run_id,command,cwd,"
            "background,timeout_ms,status,created_at,started_at,kind,source,url,pattern,event_count,"
            "max_events,delivered_event_seq,description,notify,resume_state)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                job_id,
                int(user_id),
                int(host_id),
                str(host or ""),
                thread_id,
                str(run_id or "") or None,
                str(command),
                str(cwd or ""),
                1 if background else 0,
                int(timeout_ms),
                "running",
                now,
                now,
                kind,
                source,
                str(url or ""),
                str(pattern or ""),
                0,
                int(max_events),
                0,
                clean_description(description),
                int(kind in _NOTIFIED),
                json.dumps({"child_owner": True}) if child_owner else None,
            ),
        )
        if thread_id:
            from . import chat_recaps
            chat_recaps.activity(conn, int(user_id), int(thread_id))
    return child_owner


def _start_rec(
    *, runner, job_id: str, user_id: int, host_id: int, host: str, thread_id, run_id,
    command: str, cwd: str, background: bool, timeout_ms: int, kind: str,
    source: str, url: str, pattern: str, max_events: int, description: str = "",
    child_owner: bool = False, on_prestart_cancel=None,
) -> dict:
    rec = {
        "id": job_id,
        "child_owner": child_owner,
        "on_prestart_cancel": on_prestart_cancel,
        "user_id": int(user_id),
        "host_id": int(host_id),
        "host": str(host or ""),
        "thread_id": thread_id,
        "run_id": str(run_id or "") or None,
        "command": str(command),
        "description": clean_description(description),
        "cwd": str(cwd or ""),
        "background": bool(background),
        "timeout_ms": int(timeout_ms),
        "status": "running",
        "exit_code": None,
        "error": "",
        "out": "",
        "out_bytes": 0,
        "out_chars": 0,
        "output_incomplete": False,
        "termination_confirmed": None,
        "duration_ms": None,
        "notify": kind in _NOTIFIED,
        "started": time.monotonic(),
        "last_out": 0.0,
        "kind": kind,
        "source": source,
        "url": str(url or ""),
        "pattern": str(pattern or ""),
        "event_count": 0,
        "max_events": int(max_events),
        "delivered_event_seq": 0,
        "err": "",
        "pending_events": [],
        "event_seq": 0,
        "connector": bool(getattr(runner, "connector", False)),
    }
    if kind == "monitor":
        # One writer orders persistence and delivery. _supervise drains it
        # before saving the terminal state along with any failed writes.
        rec["_write_queue"] = asyncio.Queue()
    loop = asyncio.get_running_loop()
    rec["future"] = loop.create_future()
    # Set once the terminal state is in memory, before it is saved: a
    # foreground join need not wait on the writes to answer the model.
    rec["settled"] = loop.create_future()
    rec["task"] = asyncio.create_task(_supervise(rec, runner))
    rec["task"].add_done_callback(lambda task: _cancelled_before_start(rec, task))
    _live[job_id] = rec
    return rec


# Kinds whose result reaches the model on its own from launch: a monitor's events, and a
# run_code moved to the background (app/code_mode.py _detach promises its result).
_NOTIFIED = ("monitor", "code")


def _normalize_launch(
    *, kind: str, url: str, command: str, background: bool, max_events: int,
) -> tuple[str, str, bool, int]:
    # "code": a run_code that moved to the background (app/code_mode.py).
    kind = str(kind or "") if str(kind or "") in ("monitor", "code") else "command"
    if kind == "monitor":
        background = True
    source = "ws" if (kind == "monitor" and url and not command) else "command"
    return kind, source, background, monitor_mod.max_events(max_events)


def launch(
    *,
    user_id: int,
    host_id: int,
    host: str,
    thread_id: int | None,
    run_id: str | None,
    command: str,
    cwd: str,
    background: bool,
    timeout_ms: int,
    runner,
    kind: str = "command",
    url: str = "",
    pattern: str = "",
    max_events: int = 1,
    description: str = "",
    on_prestart_cancel=None,
) -> dict:
    """Create the job row and start the executor task. Returns the live rec."""
    ensure_schema()
    kind, source, background, max_events = _normalize_launch(
        kind=kind, url=url, command=command, background=background, max_events=max_events
    )
    _admit(kind, host_id, source, user_id)
    job_id = uuid4().hex[:12]
    now = db.now()
    child_owner = _insert_job_row(
        job_id=job_id, user_id=user_id, host_id=host_id, host=host, thread_id=thread_id,
        run_id=run_id, command=command, cwd=cwd, background=background, timeout_ms=timeout_ms,
        now=now, kind=kind, source=source, url=url, pattern=pattern, max_events=max_events,
        description=description,
    )
    return _start_rec(
        runner=runner, job_id=job_id, user_id=user_id, host_id=host_id, host=host,
        thread_id=thread_id, run_id=run_id, command=command, cwd=cwd, background=background,
        timeout_ms=timeout_ms, kind=kind, source=source, url=url, pattern=pattern,
        max_events=max_events, description=description, child_owner=child_owner, on_prestart_cancel=on_prestart_cancel,
    )


async def launch_async(**kwargs) -> dict:
    """Off-loop twin of launch(): the job INSERT runs on a worker thread.

    Same admission order (caps, then the durable row, then the supervisor
    task); the INSERT is an admitted write, so it drains on cancellation.
    """
    kind, source, background, max_events = _normalize_launch(
        kind=kwargs.get("kind", "command"), url=kwargs.get("url", ""),
        command=kwargs.get("command", ""), background=kwargs.get("background", False),
        max_events=kwargs.get("max_events", 1),
    )
    kwargs["background"] = background
    host_id = kwargs.get("host_id") or 0
    _admit(kind, host_id, source, kwargs["user_id"])
    job_id = uuid4().hex[:12]
    now = db.now()
    _reserved[job_id] = {"status": "starting", "host_id": int(host_id), "source": source,
                         "user_id": int(kwargs["user_id"])}
    inserted = False

    def insert(**row):
        # Flag from inside the drained write: a cancellation raised after the
        # INSERT committed must still close the row.
        nonlocal inserted
        ensure_schema()
        child_owner = _insert_job_row(**row)
        inserted = True
        return child_owner

    try:
        child_owner = await durable_call(
            insert,
            job_id=job_id, user_id=kwargs["user_id"], host_id=host_id, host=kwargs["host"],
            thread_id=kwargs.get("thread_id"), run_id=kwargs.get("run_id"),
            command=kwargs["command"], cwd=kwargs.get("cwd", ""), background=background,
            timeout_ms=kwargs["timeout_ms"], now=now, kind=kind, source=source,
            url=kwargs.get("url", ""), pattern=kwargs.get("pattern", ""), max_events=max_events,
            description=kwargs.get("description", ""),
        )
    except BaseException:
        if inserted:
            # Cancelled between the INSERT and the supervisor: nothing will
            # ever finish this row, so close it instead of leaving a phantom
            # "running" job that cannot be joined or stopped.
            await durable_call(_abandon_launch, job_id)
        raise
    finally:
        _reserved.pop(job_id, None)
    return _start_rec(
        child_owner=child_owner, on_prestart_cancel=kwargs.get("on_prestart_cancel"),
        runner=kwargs["runner"], job_id=job_id, user_id=kwargs["user_id"], host_id=host_id,
        host=kwargs["host"], thread_id=kwargs.get("thread_id"), run_id=kwargs.get("run_id"),
        command=kwargs["command"], cwd=kwargs.get("cwd", ""), background=background,
        timeout_ms=kwargs["timeout_ms"], kind=kind, source=source, url=kwargs.get("url", ""),
        pattern=kwargs.get("pattern", ""), max_events=max_events, description=kwargs.get("description", ""),
    )


def _cancelled_before_start(rec: dict, task) -> None:
    # Cancellation before the first step never enters _supervise's finally.
    cancel = rec.pop("on_prestart_cancel", None)
    if task.cancelled() and rec.get("status") not in TERMINAL:
        rec["termination_confirmed"] = cancel is None and not rec.get("adopted") and rec.get("kind") != "code"
        if rec.get("adopted"):
            from . import agent_hub

            agent_hub._remember_cancel((rec["user_id"], rec["host_id"]), rec["id"])
        # In-memory state lands synchronously so observers of the finished
        # task already see a terminal status; only the writes are deferred.
        _apply_finish(rec, status="cancelled", exit_code=None, error="cancelled by request")

        async def _finish_cancelled():
            if cancel is not None:
                try:
                    rec["termination_confirmed"] = await cancel() is not False
                except (Exception, asyncio.CancelledError):
                    logger.exception("Failed to stop detached job %s", rec["id"])
            await _persist_terminal(rec, status="cancelled", exit_code=None, error=rec["error"])
            if rec.get("notify"):
                try:
                    await _deliver(rec)
                except Exception:
                    logger.exception("Failed to deliver command job %s", rec["id"])
            await _complete(rec)

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        cleanup = loop.create_task(_finish_cancelled())
        _persisting.add(cleanup)
        cleanup.add_done_callback(_persisting.discard)


def _is_monitor(rec: dict) -> bool:
    return str(rec.get("kind") or "") == "monitor"


def _persist_monitor_event(rec: dict, count: int) -> None:
    """Keep each batch until its receipt, even when the watch cannot restart."""
    ensure_schema()
    with db.tx() as conn:
        # Only forward: this runs in a worker thread and can land after the
        # terminal write, which already stored a later count.
        conn.execute(
            "UPDATE command_jobs SET event_count=? WHERE id=? AND event_count<?",
            (count, rec["id"], count),
        )
        if rec.get("purged"):
            return
        row = conn.execute("SELECT status,resume_state FROM command_jobs WHERE id=? FOR UPDATE", (rec["id"],)).fetchone()
        if row is None or row["status"] in TERMINAL:
            return
        state = _merge_events(row, rec["_unsaved_events"])
        conn.execute("UPDATE command_jobs SET resume_state=? WHERE id=?", (json.dumps(state), rec["id"]))


def _on_monitor_batch(rec: dict, lines: list[str], overflow: int = 0) -> None:
    if rec.get("status") in TERMINAL or rec.get("status") == "cancelling":
        return
    cap = int(rec.get("max_events") or monitor_mod.DEFAULT_MAX_EVENTS)
    room = cap - int(rec.get("event_count") or 0)
    if room <= 0:
        return
    matched = [ln for ln in lines if not monitor_mod.is_batch_note(ln)]
    added = len(matched) + max(0, int(overflow or 0))
    # Unchecked lines don't consume max_events. Warn once rather than letting
    # a stream of overlong lines wake the model indefinitely without a match.
    if not added:
        if rec.get("_warned_unchecked"):
            return
        rec["_warned_unchecked"] = True
    if added > room:
        # max_events counts matching lines: nothing past the cap is delivered.
        omitted = min(overflow, max(0, room - len(matched)))
        unchecked = [ln for ln in lines if monitor_mod.is_batch_note(ln) and "not checked:" in ln]
        lines = matched[:room]
        if omitted:
            lines.append(f"… {omitted} more lines in this batch omitted")
        lines.extend(unchecked)
        added = room
    rec["event_count"] = int(rec.get("event_count") or 0) + added
    rec["event_seq"] = int(rec.get("event_seq") or 0) + 1
    seq = int(rec["event_seq"])
    envelope = monitor_mod.event_envelope(rec, lines, seq)
    rec["_last_event"] = envelope
    rec["_last_event_lines"] = list(lines)
    rec["_last_event_at"] = time.monotonic()
    # Batches return to the loop in order. The per-job writer keeps that
    # order through persistence and delivery without blocking the loop.
    queue = rec.get("_write_queue")
    if queue is not None:
        queue.put_nowait((envelope, seq, int(rec["event_count"])))
    batcher = rec.get("batcher")
    if int(rec.get("event_count") or 0) >= cap:
        rec["_max_events_hit"] = True
    elif batcher is not None and batcher.firehose():
        rec["_firehose"] = True
        rec["error"] = "monitor auto-stopped: too many events"
    else:
        return
    # A final flush in batcher.close() already runs in the supervisor. Cancelling
    # it here would cancel the writer as the supervisor drains the last event.
    task = rec.get("task")
    if task is not None and task is not asyncio.current_task() and not task.done():
        task.cancel()


def _wrap_monitor_sink(rec: dict, sink):
    rec["_pattern"] = monitor_mod.compile_pattern(rec.get("pattern") or "")
    batcher = monitor_mod.LineBatcher(rec, lambda lines, overflow=0: _on_monitor_batch(rec, lines, overflow))
    batcher.restore(rec.get("_held_lines") or {})
    rec["batcher"] = batcher
    rec["watch"] = None

    def wrapped(text: str) -> None:
        _append_out(rec, text)
        batcher.feed(text)

    def err(text: str) -> None:
        _append_err(rec, text)

    def incomplete(value=True) -> None:
        rec["output_incomplete"] = bool(value) or bool(rec.get("adopted"))

    wrapped.incomplete = incomplete
    wrapped.err = err
    wrapped.job_id = rec["id"]
    wrapped.attached = sink.attached
    original_incomplete = getattr(sink, "incomplete", None)
    if original_incomplete:
        wrapped.incomplete = incomplete
    return wrapped, batcher


async def _monitor_writer(rec: dict) -> None:
    """Ordered, off-loop persistence/delivery for one monitor's events."""
    queue: asyncio.Queue = rec["_write_queue"]
    while True:
        item = await queue.get()
        if item is None:
            return
        envelope, seq, count = item
        # Immutable snapshot for receipt workers. A failed write stays here
        # for the next batch, detach or finish, without holding up delivery.
        rec["_unsaved_events"] = (*rec.get("_unsaved_events", ()), item)
        for attempt in range(2):
            try:
                await asyncio.to_thread(_persist_monitor_event, rec, count)
                rec.pop("_unsaved_events", None)
                break
            except Exception:
                if attempt:
                    logger.exception("Failed to persist monitor event %s:e%s", rec["id"], seq)
        try:
            await _deliver_monitor_event(rec, envelope, seq)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Monitor event write failed for job %s", rec["id"])


async def _supervise(rec: dict, runner) -> None:
    from . import agent_hub

    job_id = rec["id"]

    def sink(text: str) -> None:
        _append_out(rec, text)

    def incomplete(value=True) -> None:
        # A connector supplied only a prefix/partial output, not a stream tail.
        rec["output_incomplete"] = bool(value) or bool(rec.get("adopted"))

    def attached() -> None:
        # The connector is back: from here the job's own deadline counts.
        deadline = rec.get("_deadline")
        if deadline is not None and not deadline.expired():
            left = rec["_ends"] - time.monotonic()
            deadline.reschedule(asyncio.get_running_loop().time() + (left if left > 0 else _COLLECT_S))

    def keep_stderr(text: str, length: int) -> None:
        rec["_stderr"] = (text, length)

    sink.job_id = job_id
    sink.attached = attached
    sink.keep_stderr = keep_stderr
    sink.incomplete = incomplete
    sink.err_live = lambda text: _append_err_live(rec, text)
    batcher = None
    writer = None
    if _is_monitor(rec):
        sink, batcher = _wrap_monitor_sink(rec, sink)
        writer = asyncio.create_task(_monitor_writer(rec))
        rec["_writer"] = writer

    async def drain_writer() -> None:
        # Deliver queued monitor events (and nothing more), then stop the
        # writer. Must run before the terminal state is set: delivery drops
        # events for a finished job, which would lose the final match.
        if writer is None or writer.done():
            return
        rec["_write_queue"].put_nowait(None)
        try:
            await writer
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.exception("Monitor writer failed to drain for job %s", rec["id"])

    async def finish(**kwargs) -> None:
        await drain_writer()
        await _finish(rec, **kwargs)

    try:
        # Command runners enforce their own kill — the connector kills at the
        # deadline it was given and returns its buffered output — so this waits
        # a grace window for that result instead of cancelling at the exact
        # deadline and losing the output already captured. A command moved to
        # the background gets a second, shorter limit counted from the move.
        # Monitors are cut at their deadline: their events stream live.
        grace = 0.0 if _is_monitor(rec) else _RUNNER_GRACE_S
        # The runner enforces its own kill and needs the grace window to return
        # the output it captured. A moved command's background limit, armed
        # before this wait, ends it sooner.
        limit = rec.get("background_deadline")
        outer = rec["timeout_ms"] / 1000 + grace
        if rec.get("adopted"):
            outer -= elapsed_ms(rec) / 1000
        if limit is not None:
            outer = min(outer, max(0.0, limit - time.monotonic()))
        if rec.get("adopted"):
            # Its time went on while Fuse was away, but only the connector can
            # say how it ended: wait for that first, then see attached().
            rec["_ends"] = time.monotonic() + outer
            outer = max(outer, agent_hub.HOLD_SECONDS + _COLLECT_S)
        async with asyncio.timeout(outer) as deadline:
            rec["_deadline"] = deadline  # arm_background may move it earlier
            result = await runner(sink)
        code = getattr(result, "exit_status", None)
        code = int(code) if isinstance(code, int) else None
        combined = str(getattr(result, "output", "") or "")
        if combined and not rec.get("out"):
            _append_out(rec, combined)
            if batcher is not None:
                batcher.feed(combined)
        if batcher is not None:
            await batcher.close()
        # An automatic stop ends the watch, not necessarily the remote command.
        if rec.get("_firehose") or rec.get("_max_events_hit"):
            rec["termination_confirmed"] = code is not None and code >= 0
        if rec.get("_firehose"):
            await finish(status="cancelled", exit_code=None, error=str(rec.get("error") or "monitor auto-stopped: too many events"))
            return
        if rec.get("_max_events_hit"):
            await finish(status="completed", exit_code=code if rec["termination_confirmed"] else None,
                         error=str(rec.get("error") or ""))
            return
        if _is_monitor(rec) and rec.get("source") == "ws":
            rec["termination_confirmed"] = True
            await finish(status="completed", exit_code=0, error="")
            return
        if code is None or code < 0:
            raise RuntimeError("command ended without a normal exit status; remote outcome is unknown")
        rec["termination_confirmed"] = code is not None
        await finish(
            status="completed",
            exit_code=code,
            error="",
        )
    except agent_hub.Released:
        # detach(): no terminal state, the job goes on without this process.
        rec["_held_lines"] = await batcher.freeze() if batcher is not None else {}
        await drain_writer()
        try:
            await asyncio.to_thread(_save_detached, rec)
        except Exception:
            logger.exception("Failed to save job %s for the next start", job_id)
    except asyncio.CancelledError:
        # Uncancel before the terminal writes: a cancellation landing on one
        # of the awaited persists must not skip the job's final state.
        current = asyncio.current_task()
        if current is not None and hasattr(current, "uncancel"):
            while current.uncancel():
                pass
        if batcher is not None:
            await batcher.close()
        rec["termination_confirmed"] = False
        rec["output_incomplete"] = True
        error = str(rec.get("error") or "")
        if rec.get("_firehose"):
            await finish(status="cancelled", exit_code=None, error=error or "monitor auto-stopped: too many events")
        elif rec.get("_max_events_hit"):
            await finish(status="completed", exit_code=None, error=error)
        else:
            await finish(status="cancelled", exit_code=None,
                          error="cancellation requested; remote termination is not confirmed")
        return
    except (CommandTimedOut, TimeoutError) as exc:
        if batcher is not None:
            await batcher.close()
        rec["termination_confirmed"] = bool(getattr(exc, "termination_confirmed", False))
        if not rec["termination_confirmed"]:
            rec["output_incomplete"] = True
        extra = ""
        if _is_monitor(rec):
            extra = f"; {int(rec.get('event_count') or 0)} events"
        label = "monitor" if _is_monitor(rec) else "run_code" if rec.get("kind") == "code" else "command"
        if rec.get("background_deadline") is not None and not _is_monitor(rec):
            description = rec.get("description") or str(rec.get("command") or "")[:80]
            error = f'Background command "{description}" was stopped after reaching its background time limit'
        else:
            error = f"{label} exceeded its {int(rec['timeout_ms'])}ms execution deadline; termination requested{extra}"
        await finish(status="timed_out", exit_code=None, error=error)
    except Exception as exc:
        if batcher is not None:
            await batcher.close()
        rec["output_incomplete"] = True
        text = str(exc) or exc.__class__.__name__
        low = text.lower()
        status = "timed_out" if "timed out" in low else "interrupted"
        await finish(status=status, exit_code=None, error=text[:400])
    finally:
        if batcher is not None:
            try:
                await batcher.close()
            except Exception:
                pass
        await drain_writer()
        await _complete(rec)
        task = rec.get("watch")
        if task is not None and not task.done():
            task.cancel()


async def _acknowledge_later(rec: dict) -> None:
    try:
        await asyncio.to_thread(_acknowledge, rec)
    except Exception:
        logger.exception("Could not acknowledge inline job %s", rec["id"])


async def _complete(rec: dict) -> None:
    # A short direct join may have returned while delivery was still in flight.
    try:
        if rec.pop("_inline_taken", False):
            await _acknowledge_later(rec)
    finally:
        if not rec["future"].done():
            rec["future"].set_result(rec["status"])


def _apply_finish(rec: dict, *, status: str, exit_code: int | None, error: str) -> None:
    if rec.get("termination_confirmed") is None:
        rec["termination_confirmed"] = False
    duration = int((time.monotonic() - rec["started"]) * 1000)
    if status == "cancelled" and rec.get("user_cancelled"):
        error = f"{USER_STOPPED}; do not restart it unless the user asks. " + error
    rec.update(
        {
            "status": status,
            "exit_code": exit_code,
            "error": error,
            "duration_ms": duration,
            "out": (rec.get("out") or "")[-OUT_TAIL_CHARS:],
        }
    )
    settled = rec.get("settled")
    if settled is not None and not settled.done():
        settled.set_result(status)


def _persist_finish(rec: dict, *, status: str, exit_code: int | None, error: str, duration: int) -> bool:
    ensure_schema()
    try:
        with db.tx() as conn:
            remaining = {"child_owner": True} if rec.get("child_owner") else {}
            if _is_monitor(rec):
                # Its undelivered events outlast it, until their receipts.
                row = conn.execute("SELECT status,resume_state FROM command_jobs WHERE id=? FOR UPDATE", (rec["id"],)).fetchone()
                if row is not None:
                    state = _merge_events(row, rec.get("_unsaved_events", ()))
                    if state["child_owner"]:
                        remaining["child_owner"] = True
                    if state["events"] and not rec.get("purged"):
                        remaining["events"] = state["events"]
            # Cancellation is persisted as nonterminal until executor cleanup.
            # Accept legacy 'cancelled' rows too; retain produced output.
            conn.execute(
                "UPDATE command_jobs SET status=?, exit_code=?, error=?, `out`=?, out_bytes=?,"
                " duration_ms=?, finished_at=?, out_chars=?, output_incomplete=?, termination_confirmed=?,"
                " event_count=?, max_events=?, background=?, description=?, notify=(notify OR ?), resume_state=?"
                " WHERE id=? AND status IN ('running','cancelling','cancelled')",
                (
                    status,
                    exit_code,
                    error[:400].encode("utf-8", "replace").decode("utf-8"),
                    rec["out"].encode("utf-8", "replace").decode("utf-8"),
                    int(rec.get("out_bytes") or 0),
                    duration,
                    db.now(),
                    rec.get("out_chars"),
                    int(bool(rec.get("output_incomplete"))),
                    rec.get("termination_confirmed"),
                    int(rec.get("event_count") or 0),
                    int(rec.get("max_events") or 1),
                    int(bool(rec.get("background"))),
                    monitor_mod.stored_description(rec),
                    int(bool(rec.get("notify"))),
                    json.dumps(remaining) if remaining else None,
                    rec["id"],
                ),
            )
            if rec.get("thread_id"):
                from . import chat_recaps
                chat_recaps.terminal_activity(conn, int(rec["user_id"]), int(rec["thread_id"]))
    except Exception:
        logger.exception("Failed to persist command job %s", rec["id"])
        return False
    if rec.get("thread_id") and rec.get("background"):
        # A live job keeps its thread "running" in every sidebar: say it ended.
        # Its own transaction: start_turn locks the event cursor before
        # command_jobs rows, the reverse of doing this above.
        try:
            from . import chat_tx
            with chat_tx.transaction() as conn:
                chat_tx.thread_event(conn, int(rec["user_id"]), int(rec["thread_id"]))
        except Exception:
            logger.exception("Thread event failed for command job %s", rec["id"])
    return True


# A lost terminal write leaves the row 'running'; the next restart's recover()
# would then record a finished command as interrupted and drop its result.
PERSIST_RETRY_DELAYS = (1.0, 3.0, 10.0, 30.0)


async def _persist_terminal(rec: dict, *, status: str, exit_code: int | None, error: str) -> None:
    # A foreground join may already have answered from memory (settled):
    # until this saves, the record is the only terminal copy, so never prune it.
    rec["unpersisted"] = True
    # Through a worker thread so the loop never blocks on the pool.
    for delay in (*PERSIST_RETRY_DELAYS, None):
        if await asyncio.to_thread(
            _persist_finish, rec, status=status, exit_code=exit_code, error=error,
            duration=int(rec.get("duration_ms") or 0),
        ):
            rec.pop("unpersisted", None)
            return
        if delay is None:
            break
        await asyncio.sleep(delay)
    # Still unsaved (DB outage): the in-memory record stays authoritative and
    # is never pruned, and saving continues in the background so the row does
    # not stay 'running' for join/kill/wake.
    rec["unpersisted"] = True
    task = asyncio.create_task(_persist_later(rec, status=status, exit_code=exit_code, error=error))
    _persisting.add(task)
    task.add_done_callback(_persisting.discard)


_persisting: set[asyncio.Task] = set()


async def _persist_later(rec: dict, *, status: str, exit_code: int | None, error: str) -> None:
    while True:
        await asyncio.sleep(PERSIST_RETRY_DELAYS[-1])
        if await asyncio.to_thread(
            _persist_finish, rec, status=status, exit_code=exit_code, error=error,
            duration=int(rec.get("duration_ms") or 0),
        ):
            rec.pop("unpersisted", None)
            return


async def _finish(rec: dict, *, status: str, exit_code: int | None, error: str) -> None:
    _apply_finish(rec, status=status, exit_code=exit_code, error=error)
    if rec.get("background") and rec.get("kind") != "code":
        # How a background command or monitor ended; a run_code that moved there counts its own end.
        from . import tool_stats

        tool_stats.job(rec)
    error = rec["error"]
    # In-memory state lands first (render/job_status read it immediately).
    await _persist_terminal(rec, status=status, exit_code=exit_code, error=error)
    if rec.get("notify"):
        try:
            await _deliver(rec)
        except Exception:
            logger.exception("Failed to deliver command job %s", rec["id"])
    if status == "cancelled" and not _is_monitor(rec) and not rec.get("user_cancelled"):
        await asyncio.to_thread(_mark_delivered, [str(rec["id"])])


def _child_run_state(rec) -> str | None:
    """'active' / 'finished' for a job a subagent started; None for the main
    agent's (or an unowned) job. Thread-scoped delivery (wake turns, the next
    user turn) belongs to the main agent only: a subagent's command result
    must never surface there as if the main agent had started it."""
    run_id = rec.get("run_id")
    row = db.fetchone("SELECT parent_run_id, status FROM chat_runs WHERE id=?", (str(run_id),)) if run_id else None
    if row is None or not row["parent_run_id"]:
        return "finished" if rec.get("child_owner") else None
    return "active" if row["status"] in ("queued", "running") else "finished"


# A lock wait or deadlock on the parent's row is transient: retry before
# treating the result as one its run cannot take.
QUEUE_RETRY_DELAYS = (0.5, 2.0)


async def _queue_result(rec: dict, envelope: str, child_id: str) -> bool | None:
    """queue_child_result with retries: its answer, or None when every attempt
    failed (unknown, never "the run has finished")."""
    from . import chat_store

    for delay in (*QUEUE_RETRY_DELAYS, None):
        try:
            queued = await asyncio.to_thread(chat_store.queue_child_result, str(rec["run_id"]), envelope, child_id=child_id)
            if queued or await asyncio.to_thread(_child_run_state, rec) != "active":
                return queued
            if delay is None:
                logger.warning("Subagent queue still unavailable for job %s; leaving unacknowledged", rec["id"])
        except Exception:
            logger.exception("Queue result failed for job %s", rec["id"])
        if delay is None:
            return None
        await asyncio.sleep(delay)


async def _deliver(rec: dict) -> None:
    """Hand a terminal result to the owning run (active) or thread (idle).

    Delivery is acknowledged only when the envelope becomes durable: either
    the parent run's transcript receipt (save_turn_progress needle check,
    via the ids the runtime attaches to the injection) or a committed wake
    turn. Queueing into a live run marks nothing — if that run dies before
    consuming it, the job stays delivered=0 and the wake path still delivers.
    """
    if rec.get("status") not in TERMINAL:
        return
    # kill_command already answered the model; a cancelled receipt is noise.
    # Monitor stop still reports the event count so the model can re-arm.
    if rec.get("status") == "cancelled" and not _is_monitor(rec) and not rec.get("user_cancelled"):
        return
    run_id = rec.get("run_id")
    queued = False
    if run_id:
        queued = await _queue_result(rec, await asyncio.to_thread(notification, rec), str(rec["id"]))
    if await asyncio.to_thread(_child_run_state, rec) is not None:
        if queued is None:
            # Outcome unknown: stay undelivered (readable by id) instead of
            # acknowledging a result its live subagent never saw.
            return
        if not queued:
            # The subagent that started it has finished: nobody is waiting.
            # The result stays readable in the jobs panel and by id.
            logger.info("Command job %s outlived its subagent %s; not delivered", rec["id"], run_id)
            await asyncio.to_thread(_mark_delivered, [str(rec["id"])])
        return
    thread_id = rec.get("thread_id")
    if thread_id:
        try:
            from .chat_runs import schedule_wake

            schedule_wake(int(rec["user_id"]), thread_id)
        except Exception:
            logger.exception("Schedule command wake failed for job %s", rec["id"])


# The writer runs on the loop; a receipt prunes events on a worker thread.
_events_lock = threading.Lock()


def _keep_event(rec: dict, key: str, event: dict) -> None:
    pending = rec.setdefault(key, [])
    pending.append(event)
    if len(pending) > monitor_mod.MAX_PENDING_EVENTS:
        rec[key] = pending[-monitor_mod.MAX_PENDING_EVENTS:]


async def _deliver_monitor_event(rec: dict, envelope: str, seq: int) -> None:
    """Keep a live parent's queued batches in reserve until transcript receipt.

    A reply can finish without another inbox drain. Only then may a wake take
    those batches, ahead of the watch's terminal result.
    """
    if rec.get("status") in TERMINAL or rec.get("purged"):
        return
    run_id = rec.get("run_id")
    event = {"seq": int(seq), "envelope": envelope}
    if run_id:
        # Reserve before publishing: both a receipt and the parent's final
        # wake can race the return from the queue write.
        with _events_lock:
            _keep_event(rec, "queued_events", event)
        if await _queue_result(rec, envelope, monitor_mod.event_receipt_id(rec["id"], seq)):
            return
        child = await asyncio.to_thread(_child_run_state, rec)
        if child == "active":
            return  # Keep the unacknowledged batch for recovery.
    with _events_lock:
        if run_id:
            if event not in rec["queued_events"]:
                return  # already receipted
            rec["queued_events"].remove(event)
            if child is not None:
                return  # never wake the main agent for a subagent's watch
        _keep_event(rec, "pending_events", event)
    thread_id = rec.get("thread_id")
    if thread_id:
        try:
            from .chat_runs import schedule_wake

            schedule_wake(int(rec["user_id"]), thread_id)
        except Exception:
            logger.exception("Schedule monitor wake failed for job %s", rec["id"])


def _apply_delivery(conn, ids: list[str], scope: tuple[int, int] | None = None):
    """Mark ids delivered in conn's transaction. Returns the matching prune of
    live jobs' pending monitor events, to run only once that commits: pruned
    early, a rolled-back receipt would drop events no wake ever delivers.
    scope (user_id, thread_id) limits it to that thread's jobs: receipt ids
    from a transcript must never acknowledge another user's job."""
    jobs: list[str] = []
    events: dict[str, set[int]] = {}
    for raw in ids or []:
        ident = str(raw or "")
        parsed = monitor_mod.parse_event_receipt(ident)
        if parsed:
            job_id, seq = parsed
            events.setdefault(job_id, set()).add(seq)
        elif ident:
            jobs.append(ident)
    where, args = ("", ()) if scope is None else (" AND user_id=? AND thread_id=?", tuple(scope))
    if jobs:
        conn.executemany(
            "UPDATE command_jobs SET delivered=1 WHERE id=?" + where, [(i, *args) for i in jobs]
        )
    for job_id, sequences in events.items():
        seq = max(sequences)
        conn.execute(
            "UPDATE command_jobs SET delivered_event_seq=? WHERE id=? AND delivered_event_seq<?" + where,
            (int(seq), job_id, int(seq), *args),
        )
        row = conn.execute(
            "SELECT status,resume_state FROM command_jobs WHERE id=?" + where + " FOR UPDATE",
            (job_id, *args),
        ).fetchone()
        if row is not None:
            # A receipt can beat a retry, even before settle() prunes memory.
            # Save the missing batches in the same transaction as the receipt.
            unsaved = (_live.get(job_id) or {}).get("_unsaved_events", ())
            if not unsaved and row["resume_state"] is None:
                continue
            state = _merge_events(row, unsaved)
            # By exact number: a later, shorter batch can be taken first.
            state["events"] = [item for item in state["events"] if item["seq"] not in sequences]
            left = json.dumps(state) if state["events"] or state["child_owner"] or row["status"] not in TERMINAL else None
            count = unsaved[-1][2] if unsaved else 0
            conn.execute("UPDATE command_jobs SET resume_state=?, event_count=GREATEST(event_count,?) WHERE id=?",
                         (left, count, job_id))

    def settle():
        for job_id, sequences in events.items():
            rec = _live.get(job_id)
            if rec is None:
                continue
            if scope is not None and (rec.get("user_id"), rec.get("thread_id")) != scope:
                continue
            with _events_lock:
                rec["delivered_event_seq"] = max(int(rec.get("delivered_event_seq") or 0), max(sequences))
                # A wake can fit a later, shorter batch but not an earlier one.
                for key in ("queued_events", "pending_events"):
                    if rec.get(key):
                        rec[key] = [item for item in rec[key] if item["seq"] not in sequences]

    return settle


def _mark_delivered(ids: list[str], scope: tuple[int, int] | None = None) -> None:
    if not ids:
        return
    ensure_schema()
    with db.tx() as conn:
        settle = _apply_delivery(conn, ids, scope)
    settle()


def mark_delivered(ids: list[str], conn=None, *, user_id: int, thread_id: int) -> None:
    """Public delivery receipt for wake turns that embed envelopes in their prompt,
    limited to that user's thread. With conn (an open chat_tx.transaction) the
    receipt joins that transaction."""
    scope = (int(user_id), int(thread_id))
    if conn is not None:
        if ids:
            from . import chat_tx

            chat_tx.after_commit(_apply_delivery(conn, ids, scope))
        return
    _mark_delivered(ids, scope)


def notification(rec: dict) -> str:
    if _is_monitor(rec):
        return monitor_mod.result_envelope(rec)
    status = str(rec.get("status") or "")
    lines = [f'<command_result id="{rec["id"]}" state="{status}">']
    lines.append(f'host: {rec.get("host") or ""} command: {str(rec.get("command") or "")[:200]}')
    if _label_fields(rec):
        lines.append(f"description: {_label_fields(rec)['description']}")
    if status == "completed":
        code = rec.get("exit_code")
        lines.append(f"exit_code: {code if code is not None else 'unknown'}")
    lines.append(f"duration_ms: {rec.get('duration_ms')}")
    if rec.get("error"):
        lines.append(f"error: {str(rec['error'])[:200]}")
    fields = output_fields(rec)
    out = fields["output"]
    lines.append(f"output_chars: {fields['output_chars']}")
    lines.append(f"output_chars_exact: {str(fields['output_chars_exact']).lower()}")
    body = out if rec.get("kind") == "code" else out[-1500:]
    if fields["truncated"] or len(body) < len(out):
        lines.append("output: partial (total unknown)" if fields["output_mode"] == "partial" else "output: retained tail")
    lines.append("")
    lines.append(body or "(no output)")
    lines.append("</command_result>")
    return "\n".join(lines)


def _settle_ended_subagents() -> None:
    """Settle results queued into a live subagent whose run then ended without
    reading them (or was cut off by a restart). Nothing delivers them any more,
    as when a job outlives its subagent (_deliver)."""
    ensure_schema()
    rows = db.fetchall(
        "SELECT j.id FROM command_jobs j JOIN chat_runs r ON r.id=j.run_id"
        " WHERE j.notify=1 AND j.delivered=0"
        " AND j.status IN ('completed','timed_out','cancelled','interrupted','lost')"
        " AND r.parent_run_id IS NOT NULL AND r.status NOT IN ('queued','running')"
    )
    _mark_delivered([row["id"] for row in rows])


def cancel_orphans() -> None:
    """Stop live jobs whose thread is gone: retries a thread delete's
    cancel_thread that failed or never ran (bounded by the live caps).
    Called by the maintenance loop, so it settles ended subagents' results too."""
    try:
        _settle_ended_subagents()
    except Exception:
        logger.exception("Failed to settle command results of ended subagents")
    live = [rec for rec in list(_live.values())
            if rec.get("thread_id") and rec.get("status") not in TERMINAL and rec.get("status") != "cancelling"]
    ids = sorted({int(rec["thread_id"]) for rec in live})
    if not ids:
        return
    present = {int(row["id"]) for row in db.fetchall(
        f"SELECT id FROM chat_threads WHERE id IN ({','.join('?' for _ in ids)})", tuple(ids)
    )}
    for rec in live:
        if int(rec["thread_id"]) not in present:
            _kill_from_anywhere(rec)


def _pending_monitor_events(user_id=None, thread_id=None):
    """Snapshot the wakeable batches. Queued batches belong to the live run first."""
    live = [rec for rec in list(_live.values())
            if rec.get("thread_id") and _is_monitor(rec) and (rec.get("pending_events") or rec.get("queued_events"))
            and (user_id is None or (rec.get("user_id"), rec.get("thread_id")) == (user_id, thread_id))]
    ids = sorted({str(rec["run_id"]) for rec in live if rec.get("run_id")})
    owners = {row["id"]: row for row in db.fetchall(
        f"SELECT id,parent_run_id,status FROM chat_runs WHERE id IN ({','.join('?' for _ in ids)})", tuple(ids),
    )} if ids else {}
    for rec in live:
        owner = owners.get(rec.get("run_id"))
        if rec.get("child_owner") or (owner and owner["parent_run_id"]):
            continue
        with _events_lock:
            pending = list(rec.get("pending_events") or [])
            if not owner or owner["status"] not in ("queued", "running"):
                pending.extend(rec.get("queued_events") or [])
        if pending:
            yield rec, sorted(pending, key=lambda item: item["seq"])


def pending_wake_threads() -> list[dict]:
    """Lightweight discovery for command-only capacity-deferred wakes."""
    ensure_schema()
    threads = {(row["user_id"], row["thread_id"]) for row in db.fetchall(
        "SELECT DISTINCT user_id,thread_id FROM command_jobs WHERE thread_id IS NOT NULL AND notify=1"
        " AND delivered=0 AND status IN ('completed','timed_out','cancelled','interrupted','lost')"
        " AND NOT EXISTS (SELECT 1 FROM chat_runs r WHERE r.id=command_jobs.run_id AND r.parent_run_id IS NOT NULL)"
        " AND COALESCE(CASE WHEN json_valid(resume_state) THEN json_extract(resume_state, '$.child_owner') END,'false') NOT IN ('true','1')"
    )}
    for rec, _ in _pending_monitor_events():
        threads.add((rec["user_id"], rec["thread_id"]))
    return [{"user_id": uid, "thread_id": tid, "resumed_at": ""} for uid, tid in threads]


def pending_envelopes(user_id: int, thread_id: int) -> list[dict]:
    """Undelivered results and monitor events (peek; wake builds text from these)."""
    ensure_schema()
    rows = db.fetchall(
        "SELECT * FROM command_jobs WHERE user_id=? AND thread_id=? AND notify=1"
        " AND delivered=0 AND status IN ('completed','timed_out','cancelled','interrupted','lost')"
        " AND NOT EXISTS (SELECT 1 FROM chat_runs r WHERE r.id=command_jobs.run_id AND r.parent_run_id IS NOT NULL)"
        " AND COALESCE(CASE WHEN json_valid(resume_state) THEN json_extract(resume_state, '$.child_owner') END,'false') NOT IN ('true','1')"
        " ORDER BY finished_at",
        (int(user_id), int(thread_id)),
    )
    commands: list[dict] = []
    monitors: list[dict] = []
    events: list[dict] = []
    for row in rows:
        rec = dict(row)
        item = {"id": rec["id"], "envelope": notification(rec), "result": render(rec, tool="get_command_output")[1]}
        if _is_monitor(rec):
            monitors.append(item)
        else:
            commands.append(item)
    for rec, pending in _pending_monitor_events(int(user_id), int(thread_id)):
        for item in pending:
            events.append({
                "id": monitor_mod.event_receipt_id(rec["id"], item["seq"]),
                "envelope": item["envelope"],
                "result": render(rec, tool="monitor")[1],
            })
    # A fast watch can finish before its first wake. Its matches must precede
    # the terminal result, even when they span more than one wake.
    return commands[:WAKE_COMMAND_LIMIT] + (events + monitors)[:WAKE_MONITOR_LIMIT]


def take_thread_results(user_id: int, thread_id: int) -> list[str]:
    """Peek undelivered terminal results for injection into a live parent turn.

    Purely non-destructive: the caller must persist the envelopes and pass
    their ids via save_turn_progress(extra={"command_delivery_ids": ...});
    the needle-checked receipt there is the only thing that marks delivery.
    """
    items = pending_envelopes(user_id, thread_id)
    return [item["envelope"] for item in items]


def _row_rec(row) -> dict | None:
    if row is None:
        return None
    return dict(row)


def _get(job_id: str, user_id: int) -> dict | None:
    rec = _live.get(job_id)
    if rec is not None:
        if rec.get("user_id") != int(user_id):
            return None
        return rec
    ensure_schema()
    row = db.fetchone(
        "SELECT * FROM command_jobs WHERE id=? AND user_id=?", (str(job_id), int(user_id))
    )
    return _row_rec(row)


def _get_scoped(job_id: str, user_id: int, thread_id=None) -> dict | None:
    """A job as seen from one chat: agents cannot join or kill another
    thread's commands by id."""
    rec = _get(job_id, user_id)
    if rec is None or thread_id is None:
        return rec
    owner = rec.get("thread_id")
    if owner is not None and str(owner) != str(thread_id):
        return None
    return rec


async def _get_scoped_async(job_id: str, user_id: int, thread_id=None) -> dict | None:
    job_id = str(job_id or "")
    if job_id in _live:
        return _get_scoped(job_id, user_id, thread_id)
    return await asyncio.to_thread(_get_scoped, job_id, user_id, thread_id)


_inline_job = ContextVar("inline_job", default=None)
_checkpoint_receipts = ContextVar("checkpoint_receipts", default=())


@contextmanager
def defer_inline_receipts(job):
    """Bind a checkpointed tool call. Direct callers still acknowledge inline."""
    token = _inline_job.set(job)
    try:
        yield
    finally:
        _inline_job.reset(token)


@contextmanager
def checkpoint_receipts(jobs):
    """Freeze receipts with the snapshot, not when its worker gets the DB lock.
    A run_code helper only counts once the enclosing call has a result."""
    complete = {j.call_id for j in jobs if not j.parent and j.done and j.text
                and j.text != "Tool interrupted." and j.trace.get("kind") != "internal_exception"}
    receipts = tuple((j.call_id, j._inline_receipt) for j in jobs
                     if j.done and j.call_id in complete and getattr(j, "_inline_receipt", None)
                     and j.trace.get("child_id") == j._inline_receipt)
    token = _checkpoint_receipts.set(receipts)
    try:
        yield
    finally:
        _checkpoint_receipts.reset(token)


def inline_receipts(messages) -> set[str]:
    receipts = _checkpoint_receipts.get()
    if not receipts:
        return set()
    saved = {str(m.get("tool_call_id") or "") for m in messages
             if isinstance(m, dict) and m.get("role") == "tool" and m.get("content")}
    return {ident for call_id, ident in receipts if call_id in saved}


def mark_notified(rec: dict) -> None:
    """The running envelope reached the model: terminal results must be delivered.

    If the job completed between the join timeout and this handoff, the terminal
    result is returned inline instead; suppress the automatic notification.
    """
    if rec.get("status") in TERMINAL:
        if _inline_job.get() is None:
            _mark_delivered([str(rec["id"])])
        return
    rec["notify"] = True
    ensure_schema()
    with db.tx() as conn:
        # Also saves a move to the background (arm_background, on the loop).
        conn.execute("UPDATE command_jobs SET notify=1, background=?, timeout_ms=? WHERE id=?",
                     (int(bool(rec.get("background"))), int(rec["timeout_ms"]), str(rec["id"])))
        if rec.get("background_deadline") is not None:
            # Its limit is Fuse's own: the connector knows only a later kill.
            state = {"moved": True, "child_owner": bool(rec.get("child_owner"))}
            conn.execute("UPDATE command_jobs SET resume_state=? WHERE id=?", (json.dumps(state), str(rec["id"])))


async def _withdraw_delivery(rec: dict, deadline: float | None = None) -> None:
    """A terminal result is returned inline: stop its automatic delivery. Its
    write or notification may still be in flight, so wait for that instead of
    dropping an empty queue just before delivery."""
    if not rec.get("notify"):
        return
    job = _inline_job.get()
    if job is not None:
        job._inline_receipt = str(rec["id"])
        return
    fut = rec.get("future")
    if fut is not None and not fut.done():
        if deadline is None:
            await asyncio.shield(fut)
        else:
            remaining = deadline - time.monotonic()
            if remaining > 0:
                await asyncio.wait({fut}, timeout=remaining)
            if not fut.done():
                rec["_inline_taken"] = True
                return
    if deadline is None:
        await asyncio.to_thread(_acknowledge, rec)
        return
    write = asyncio.create_task(_acknowledge_later(rec))
    _persisting.add(write)
    write.add_done_callback(_persisting.discard)
    remaining = deadline - time.monotonic()
    if remaining > 0:
        await asyncio.wait({write}, timeout=remaining)


async def hand_off(rec: dict) -> bool:
    """mark_notified off the loop: True when the job still runs, so its result
    is delivered on its own. False when it ended while that was written: the
    caller returns the result inline and it is not delivered again."""
    await asyncio.to_thread(mark_notified, rec)
    if rec.get("status") not in TERMINAL:
        return True
    await _withdraw_delivery(rec)
    return False


def arm_background(rec: dict, limit_ms: int = BACKGROUND_DEFAULT_MS) -> None:
    """Start the background limit now. A moved command's 30 minutes count from
    the move, not from when it was launched; timeout_ms, which reads next to
    the time since launch, becomes that limit."""
    rec["background"] = True
    rec["timeout_ms"] = min(int(rec["timeout_ms"]), elapsed_ms(rec) + max(1, int(limit_ms)))
    rec["background_deadline"] = time.monotonic() + max(1, int(limit_ms)) / 1000
    deadline = rec.get("_deadline")
    if deadline is not None:
        # The supervisor's wait already started with the launch budget: pull
        # it in so the job ends at the limit counted from this move.
        try:
            when = asyncio.get_running_loop().time() + max(1, int(limit_ms)) / 1000
        except RuntimeError:
            when = None
        if when is not None and (deadline.when() is None or when < deadline.when()):
            deadline.reschedule(when)


_NOT_FOUND = "job not found (command jobs only; if this is a subagent id, use get_subagent_output)"


def _not_found(tool: str, job_id: str) -> tuple[str, dict]:
    return _NOT_FOUND, {"name": tool, "status": "error", "error": "not found", "child_id": str(job_id or "")}


def _acknowledge(rec: dict) -> None:
    """An inline terminal receipt supersedes automatic delivery."""
    if not rec.get("notify"):
        return  # never queued nor woken for: nothing to supersede
    run_id = rec.get("run_id")
    if run_id:
        try:
            from . import chat_store

            chat_store.drop_pending_child_result(str(run_id), str(rec["id"]))
        except Exception:
            # The queued receipt stays and may reach the model a second time.
            logger.exception("Could not drop queued receipt of job %s from run %s", rec["id"], run_id)
    _mark_delivered([str(rec["id"])])


async def join(job_id: str, user_id: int, wait_s: float, *, thread_id=None, run_id=None) -> tuple[str, dict]:
    """Wait for a job up to wait_s; returns a terminal or running envelope.

    With run_id, the wait also ends when anything else arrives in that run's
    inbox (run_inbox): the trace then carries early_return so the caller can
    say why it is still running.
    """
    deadline = time.monotonic() + wait_s
    rec = await _get_scoped_async(job_id, user_id, thread_id)
    if rec is None:
        return _not_found("get_command_output", job_id)
    inspect_only = _is_monitor(rec) and rec.get("status") not in TERMINAL
    wait_for = 0.0 if inspect_only else wait_s
    arrival = ""
    if rec.get("status") not in TERMINAL and wait_for > 0:
        # A job nothing will deliver is answered from memory; one that may
        # be delivered waits for that, so the join can supersede it.
        fut = rec.get("future") if rec.get("notify") else rec.get("settled") or rec.get("future")
        if fut is not None and not fut.done():
            from . import run_inbox

            # Never cancels the job; CancelledError propagates: Stop must
            # interrupt the join.
            _finished, arrival = await run_inbox.wait_or_arrival(
                asyncio.shield(fut), max(0.0, deadline - time.monotonic()), run_id, ignore={str(rec["id"])}
            )
    if rec.get("status") in TERMINAL:
        await _withdraw_delivery(rec, deadline)
        return render(rec, tool="get_command_output")
    text, trace = render(rec, tool="get_command_output")
    if inspect_only and wait_s > 0:
        text += "\nEvents are injected automatically; waiting does not apply to a live monitor."
    # A join's running trace otherwise names the command's own deadline. The
    # row shows how long this wait itself will sit before it gives up.
    if not inspect_only and wait_for > 0:
        trace["timeout_ms"] = int(wait_for * 1000)
    if arrival:
        trace["early_return"] = True
    return text, trace


def kill(job_id: str, user_id: int, *, thread_id=None) -> tuple[str, dict]:
    rec = _get_scoped(str(job_id or ""), int(user_id), thread_id)
    if rec is None:
        return _not_found("kill_command", job_id)
    if rec.get("status") in TERMINAL:
        _acknowledge(rec)
        return render(rec, tool="kill_command")
    return _kill(rec)


async def kill_async(job_id: str, user_id: int, *, thread_id=None) -> tuple[str, dict]:
    """Cancel on the owning loop; lookups and terminal receipts may need SQL."""
    rec = await _get_scoped_async(job_id, user_id, thread_id)
    if rec is None:
        return _not_found("kill_command", job_id)
    if rec.get("status") in TERMINAL:
        await _withdraw_delivery(rec)
        return render(rec, tool="kill_command")
    return _kill(rec)


def _kill(rec: dict) -> tuple[str, dict]:
    if rec.get("status") == "cancelling":
        return render(rec, tool="kill_command")
    task = rec.get("task")
    rec["status"] = "cancelling"
    if task is not None and not task.done():
        task.cancel()
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        _persist_cancelling(str(rec["id"]))
    else:
        # Off the loop: a stalled database must not block every chat. The
        # terminal write supersedes this one whichever lands first.
        write = loop.create_task(asyncio.to_thread(_persist_cancelling, str(rec["id"])))
        _persisting.add(write)
        write.add_done_callback(_persisting.discard)
    return render(rec, tool="kill_command")


def _persist_cancelling(job_id: str) -> None:
    try:
        ensure_schema()
        with db.tx() as conn:
            conn.execute(
                "UPDATE command_jobs SET status='cancelling', error='cancellation requested'"
                " WHERE id=? AND status='running'",
                (job_id,),
            )
    except Exception:
        # The job's own terminal write still settles the row.
        logger.exception("Failed to persist cancellation of command job %s", job_id)


# command_jobs without out: list_thread_jobs polls every few seconds and
# reads a job's retained output only when this process does not hold it live.
_JOB_META_COLUMNS = (
    "id,user_id,host_id,host,thread_id,run_id,command,cwd,background,timeout_ms,status,exit_code,error,"
    "out_bytes,duration_ms,notify,delivered,created_at,started_at,finished_at,out_chars,output_incomplete,"
    "termination_confirmed,kind,source,url,pattern,event_count,max_events,delivered_event_seq,description"
)


def list_thread_jobs(user_id: int, thread_id: int, known: dict | None = None) -> list[dict]:
    """Running background jobs for a thread (dashboard job list).

    known: job id -> the output_chars a page holds of that job. A live job's
    output then starts there (output_from) when its retained tail still
    covers that point."""
    ensure_schema()
    rows = [dict(row) for row in db.fetchall(
        f"SELECT {_JOB_META_COLUMNS} FROM command_jobs"
        " WHERE user_id=? AND thread_id=? AND background=1 AND finished_at IS NULL"
        " AND status IN ('running','cancelling')"
        " ORDER BY created_at",
        (int(user_id), int(thread_id)),
    )]
    live = {row["id"]: _live.get(row["id"]) for row in rows}
    cold = [ident for ident, rec in live.items() if rec is None]
    if cold:
        outs = {item["id"]: item["out"] for item in db.fetchall(
            f"SELECT id,`out` FROM command_jobs WHERE id IN ({','.join('?' for _ in cold)})", tuple(cold),
        )}
        for row in rows:
            if row["id"] in outs:
                row["out"] = outs[row["id"]]
    from datetime import datetime, timezone

    # Jobs started by a subagent belong in that subagent's view, not the root's.
    run_ids = sorted({str(row["run_id"]) for row in rows if row["run_id"]})
    child_runs: set[str] = set()
    if run_ids:
        placeholders = ",".join("?" for _ in run_ids)
        child_runs = {
            str(item["id"]) for item in db.fetchall(
                f"SELECT id FROM chat_runs WHERE id IN ({placeholders}) AND parent_run_id IS NOT NULL",
                tuple(run_ids),
            )
        }

    out: list[dict] = []
    for row in rows:
        rec = live[row["id"]]
        if rec is not None:
            with _out_lock:
                rec = dict(rec)
        elapsed = None
        if rec is not None and rec.get("started"):
            elapsed = int((time.monotonic() - float(rec["started"])) * 1000)
        started_ms = row_start_ms(row)
        if elapsed is None:
            elapsed = row_elapsed_ms(row)
        item = {
            "id": row["id"],
            "host": row["host"] or "",
            "command": str(row["command"] or row.get("url") or "")[:200],
            "started_ms": started_ms,
            "elapsed_ms": elapsed or 0,
            "status": "running",
            "agent_run_id": str(row["run_id"]) if row["run_id"] and str(row["run_id"]) in child_runs else None,
            **_identity_fields(rec if rec is not None else dict(row)),
            **_label_fields(rec if rec is not None else dict(row)),
        }
        live_rec = rec if rec is not None else dict(row)
        if str(live_rec.get("kind") or row.get("kind") or "") == "monitor":
            item.update(_monitor_trace_fields(live_rec))
            item["kind"] = "monitor"
            item["name"] = "monitor"
        held = (known or {}).get(row["id"])
        if rec is not None and item["output_chars_exact"] and held is not None and item["output_start"] <= held <= item["output_chars"]:
            item["output"] = item["output"][held - item["output_start"]:]
            item["output_from"] = held
        out.append(item)
    return out


def reconcile_jobs(user_id: int, thread_id: int, job_ids: list[str]) -> dict:
    """Resolve ALL referenced IDs, account+thread scoped, with no age/count cutoff.

    Read-only: does not join, cancel, consume notifications, or mark delivery.
    SQL is batched below SQLite's parameter limit. Missing/foreign IDs are
    indistinguishable and returned in `missing`, never invented as terminal.
    """
    ids = list(dict.fromkeys(i for i in job_ids if isinstance(i, str) and 0 < len(i) <= 128))
    ensure_schema()
    found = {}
    for start in range(0, len(ids), 400):
        batch = ids[start:start + 400]
        placeholders = ",".join("?" for _ in batch)
        rows = db.fetchall(
            f"SELECT * FROM command_jobs WHERE user_id=? AND thread_id=? AND id IN ({placeholders})",
            (int(user_id), int(thread_id), *batch),
        )
        for row in rows:
            rec = dict(row)
            live = _live.get(rec["id"])
            if live is not None and live.get("user_id") == int(user_id) and live.get("thread_id") == thread_id:
                rec = live
            _, view = render(rec, tool="get_command_output")
            found[rec["id"]] = view
    return {"jobs": {i: found[i] for i in ids if i in found}, "missing": [i for i in ids if i not in found]}


def recent_terminal_jobs(user_id: int, thread_id: int, window_s: int = 300, *, done: set[str] | None = None) -> list[dict]:
    """Recently finished background jobs whose output the page does not already hold."""
    ensure_schema()
    from datetime import datetime, timedelta, timezone

    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=int(window_s))).strftime("%Y-%m-%dT%H:%M:%SZ")
    held = tuple(done or ())
    exclude = f" AND id NOT IN ({','.join('?' for _ in held)})" if held else ""
    rows = db.fetchall(
        "SELECT * FROM command_jobs WHERE user_id=? AND thread_id=? AND background=1"
        " AND status IN ('completed','timed_out','cancelled','interrupted','lost') AND finished_at>=?"
        f"{exclude} ORDER BY finished_at DESC",
        (int(user_id), int(thread_id), cutoff, *held),
    )
    result = []
    for row in rows:
        _, view = render(dict(row), tool="get_command_output")
        result.append(view)
    return result


async def kill_thread_job(user_id: int, thread_id: int, job_id: str) -> tuple[str, dict] | None:
    """Stop only a background job belonging to this account and thread. Runs on
    the loop that owns the job's task; its database work is on worker threads."""
    rec = await asyncio.to_thread(_get, job_id, user_id)
    if rec is None or rec.get("thread_id") != thread_id or not rec.get("background"):
        return None
    if rec.get("status") in TERMINAL:
        # The dashboard returns only the status, not a receipt for the result.
        return render(rec, tool="kill_command")
    if rec.get("status") != "cancelling":
        rec["user_cancelled"] = True
        rec["notify"] = True  # saved with the terminal state (_persist_finish)
    return _kill(rec)


def job_status(user_id: int, job_id: str) -> str | None:
    """Terminal/live state for transcript finalization. None when unknown."""
    rec = _live.get(str(job_id))
    if rec is not None:
        if rec.get("user_id") != int(user_id):
            return None
        state = str(rec.get("status") or "")
        return state or "running"
    ensure_schema()
    row = db.fetchone(
        "SELECT status FROM command_jobs WHERE id=? AND user_id=?", (str(job_id), int(user_id))
    )
    return str(row["status"]) if row else None


def is_running(user_id: int, job_id: str) -> bool:
    """A background job this process supervises and nobody has stopped."""
    rec = _live.get(str(job_id))
    return bool(rec and rec.get("user_id") == int(user_id) and rec.get("background") and rec.get("status") == "running")


def _kill_logged(rec: dict) -> None:
    try:
        # A stop that raced completion isn't a receipt for the result.
        if rec.get("status") not in TERMINAL:
            _kill(rec)
    except Exception:
        logger.exception("Failed to cancel command job %s", rec["id"])


def _kill_from_anywhere(rec: dict) -> None:
    """kill() for callers that may be on a worker thread (the reaper,
    abort_active, a thread delete). The job's task is not thread-safe, and
    kill's check-then-set on the status must not interleave with the job's own
    finish, so the kill runs on the loop that owns the job."""
    task = rec.get("task")
    loop = task.get_loop() if task is not None else None
    try:
        here = asyncio.get_running_loop()
    except RuntimeError:
        here = None
    if loop is None or here is loop:
        _kill_logged(rec)
        return
    try:
        loop.call_soon_threadsafe(_kill_logged, rec)
    except RuntimeError:
        pass  # loop closed: shutdown has already cancelled its jobs


def purge_child_jobs(conn, user_id: int, thread_id: int, run_ids: set[str]) -> None:
    """Retire this branch's jobs before their ownership rows disappear."""
    from . import chat_tx

    marks = ",".join("?" for _ in run_ids)
    conn.execute(
        "UPDATE command_jobs SET delivered=1, resume_state=?,"
        " status=CASE WHEN status='running' THEN 'cancelling' ELSE status END"
        f" WHERE user_id=? AND thread_id=? AND run_id IN ({marks})",
        (json.dumps({"child_owner": True}), user_id, thread_id, *run_ids),
    )

    def settle():
        for rec in list(_live.values()):
            if rec.get("run_id") not in run_ids:
                continue
            with _events_lock:
                rec.update(child_owner=True, purged=True, pending_events=[], queued_events=[])
            if rec.get("status") not in TERMINAL and rec.get("status") != "cancelling":
                _kill_from_anywhere(rec)

    chat_tx.after_commit(settle)


def cancel_run(run_id: str) -> None:
    """Stop/cancel path: cancel shell jobs owned by a chat run. Monitors stay."""
    if not run_id:
        return
    for rec in list(_live.values()):
        if rec.get("run_id") != str(run_id):
            continue
        if _is_monitor(rec):
            continue
        if rec.get("status") in TERMINAL or rec.get("status") == "cancelling":
            continue
        _kill_from_anywhere(rec)


def cancel_user(user_id: int) -> None:
    """Account delete: stop every live job of the user, including monitors."""
    for rec in list(_live.values()):
        if rec.get("user_id") != int(user_id):
            continue
        if rec.get("status") in TERMINAL or rec.get("status") == "cancelling":
            continue
        _kill_from_anywhere(rec)


def cancel_thread(user_id: int, thread_id: int) -> None:
    """Thread delete: stop every live job on the thread, including monitors."""
    if not thread_id:
        return
    for rec in list(_live.values()):
        if rec.get("user_id") != int(user_id) or rec.get("thread_id") != int(thread_id):
            continue
        if rec.get("status") in TERMINAL or rec.get("status") == "cancelling":
            continue
        _kill_from_anywhere(rec)


# Rendering lives in command_render; imported last because it reads this
# module's constants and helpers (see the matching note there).
from .command_render import (  # noqa: E402
    _identity_fields,
    _monitor_trace_fields,
    call_timeout_ms,
    output_fields,
    render,
)
