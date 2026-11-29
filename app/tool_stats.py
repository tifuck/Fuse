"""Hourly success and failure counts of dashboard tool calls.

tool_failures keeps the detail of each failed call; this keeps the
denominator: one row per UTC hour, tool, phase, model, status and error kind,
with call counts, summed and longest latency, and output size. Nothing about
who made a call or what it carried is stored (no user, thread, arguments or
output), so the rates are safe to show any admin or hand to an analysis model.

Calls are counted in memory and written as one sorted upsert batch at most
every FLUSH_S seconds, off the event loop; summary() and shutdown flush the
rest. Counting never raises into a chat stream.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from . import db
from .tool_failures import classify

logger = logging.getLogger(__name__)

FLUSH_S = 10
RETENTION_DAYS = 365
PRUNE_S = 6 * 3600

_lock = threading.Lock()
# (hour, tool, phase, model, status, kind) -> [calls, total_ms, max_ms, out_chars, truncated]
_pending: dict[tuple, list[int]] = {}
_flushed = time.monotonic()
_pruned = -PRUNE_S
_task: asyncio.Future | None = None


def _hour(hours_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:00:00Z")


def record(name: str, trace: dict | None, *, phase: str = "", model: str = "", latency_ms: int | None = None) -> None:
    """Count one settled call. phase: '' a direct call, 'code' a call a
    run_code snippet made, 'code_bg' one it made after moving to the background."""
    global _flushed, _task
    try:
        trace = trace or {}
        status, kind = str(trace.get("status") or ""), str(trace.get("kind") or "")
        if kind == "not_run":
            status, kind = "not_run", ""
        elif status in ("error", "interrupted"):
            kind = classify(str(trace.get("error") or ""), kind=kind)
        else:
            status, kind = "ok", ""
        key = (_hour(), str(name or "unknown")[:64], phase[:16], str(model or "")[:255], status, kind)
        ms = max(0, int(latency_ms or 0))
        with _lock:
            row = _pending.setdefault(key, [0, 0, 0, 0, 0])
            row[0] += 1
            row[1] += ms
            row[2] = max(row[2], ms)
            row[3] += max(0, int(trace.get("output_chars") or 0))
            row[4] += 1 if trace.get("truncated") else 0
        if time.monotonic() - _flushed >= FLUSH_S and (_task is None or _task.done()):
            _flushed = time.monotonic()
            _task = asyncio.get_running_loop().create_task(asyncio.to_thread(flush))
    except Exception:
        logger.debug("tool stats skipped", exc_info=True)


def flush() -> None:
    """Write every pending count in one transaction. Never raises."""
    global _pruned
    with _lock:
        # Sorted by key: two flushes at once take their row locks in one order.
        batch = sorted((*key, *vals) for key, vals in _pending.items())
        _pending.clear()
    if not batch:
        return
    try:
        with db.tx() as conn:
            conn.executemany(
                """INSERT INTO tool_stats_hourly
                     (hour, tool, phase, model, status, kind, calls, total_ms, max_ms, out_chars, truncated)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(hour, tool, phase, model, status, kind) DO UPDATE SET
                     calls=calls+excluded.calls, total_ms=total_ms+excluded.total_ms,
                     max_ms=MAX(max_ms, excluded.max_ms), out_chars=out_chars+excluded.out_chars,
                     truncated=truncated+excluded.truncated""",
                batch,
            )
            if time.monotonic() - _pruned >= PRUNE_S:
                conn.execute("DELETE FROM tool_stats_hourly WHERE hour < ?", (_hour(RETENTION_DAYS * 24),))
                _pruned = time.monotonic()
    except Exception:
        # shortcut: a failed batch is dropped, not retried (counts, not records); requeue it if outages must not lose any.
        logger.warning("tool stats: dropped a batch of %d rows", len(batch), exc_info=True)


def summary(*, hours: int = 168) -> dict:
    """Every call's outcome over the last hours, by tool, model and phase.
    failure_rate and avg_ms cover the calls that ran (ok + error); interrupted
    (a stop) and not_run (held back by the step gate) are counted apart."""
    flush()
    hours = max(1, min(int(hours), 24 * 365))
    rows = db.fetchall(
        """SELECT tool, phase, model, status, kind, SUM(calls) AS calls, SUM(total_ms) AS total_ms, MAX(max_ms) AS max_ms
           FROM tool_stats_hourly WHERE hour >= ? GROUP BY tool, phase, model, status, kind""",
        (_hour(hours),),
    )
    out: dict = {"hours": hours, "calls": 0, "by_tool": {}, "by_model": {}, "by_phase": {}, "by_kind": {}}
    for r in rows:
        n, status = int(r["calls"] or 0), str(r["status"])
        out["calls"] += n
        if status == "error":
            out["by_kind"][r["kind"]] = out["by_kind"].get(r["kind"], 0) + n
        for group, key in (("by_tool", r["tool"]), ("by_model", r["model"] or "unknown"), ("by_phase", r["phase"] or "direct")):
            g = out[group].setdefault(key, {"calls": 0, "ok": 0, "error": 0, "interrupted": 0, "not_run": 0,
                                            "total_ms": 0, "max_ms": 0})
            g["calls"] += n
            g[status] = g.get(status, 0) + n
            if status in ("ok", "error"):
                g["total_ms"] += int(r["total_ms"] or 0)
                g["max_ms"] = max(g["max_ms"], int(r["max_ms"] or 0))
    for group in ("by_tool", "by_model", "by_phase"):
        for g in out[group].values():
            ran = g["ok"] + g["error"]
            g["failure_rate"] = round(g["error"] / ran, 4) if ran else None
            g["avg_ms"] = round(g.pop("total_ms") / ran) if ran else None
        out[group] = dict(sorted(out[group].items(), key=lambda item: -item[1]["calls"]))
    out["by_kind"] = dict(sorted(out["by_kind"].items(), key=lambda item: -item[1]))
    return out
