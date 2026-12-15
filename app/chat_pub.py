"""Group-commit event publication (one FIFO queue, one committer task)."""
from __future__ import annotations

import logging
import asyncio
import collections
import random
import threading

from . import chat_tx
from .database_errors import is_lock_conflict

logger = logging.getLogger(__name__)



# --- Group-commit publication -------------------------------------------------
# Live run/agent progress is published through one FIFO queue drained by a
# single committer task. Each user's share of a batch is a tiny transaction of
# its own (cursor upsert, inserts, cursor bump) that never carries run
# payloads, so the per-user cursor row is only ever held for a few small
# statements regardless of how many subagents stream concurrently, and a user
# whose rows another transaction holds delays only their own events.
# Durable-but-slow work (the chat_runs message/request rewrite) happens in
# separate, per-run transactions.

_PUB_BATCH = 128
_PUB_MAX_DEPTH = 2048
# Seconds a user's events wait for a row lock (their runs' rows, their event
# cursor) before the committer requeues them and goes on with everyone else's
# (MariaDB's own wait is 50 s), and rounds in a row they may be requeued
# before they fail, about as long as one such wait.
_PUB_LOCK_WAIT = 1
_PUB_DEFER_MAX = 50
_pub_queue: collections.deque = collections.deque()
_pub_lock = threading.Lock()
_pub_loop: asyncio.AbstractEventLoop | None = None
_pub_gate: asyncio.Event | None = None
_pub_task: asyncio.Task | None = None
_pub_stopping = False


def start_publisher():
    """Bind the committer to the running loop (application lifespan)."""
    global _pub_loop, _pub_gate, _pub_task, _pub_stopping
    if _pub_gate is not None and _pub_task is not None and not _pub_task.done():
        return
    _pub_loop = asyncio.get_running_loop()
    _pub_stopping = False
    _pub_gate = asyncio.Event()
    _pub_task = _pub_loop.create_task(_pub_committer(), name="fuse-event-publisher")


async def stop_publisher():
    global _pub_task, _pub_stopping, _pub_loop, _pub_gate
    task = _pub_task
    if task is None:
        return
    with _pub_lock:
        _pub_stopping = True
    _pub_gate.set()
    try:
        # Accepted work drains before the database pool is closed. Cancelling
        # a to_thread waiter would leave its transaction running unobserved.
        await asyncio.shield(task)
    finally:
        if task.done():
            _pub_task = None
            _pub_loop = None
            _pub_gate = None


def _publish_submit(user_id, type, thread_id, payload, guard_run=None, future=None, stale=None):
    """Enqueue one event; safe from worker threads. FIFO order is preserved."""
    with _pub_lock:
        if _pub_stopping:
            raise RuntimeError("Event publisher is stopping")
        if len(_pub_queue) >= _PUB_MAX_DEPTH:
            # Fail the flush explicitly; never drop an ordered patch or grow
            # an unbounded queue while storage is unavailable.
            raise RuntimeError("Event publication queue is full")
        _pub_queue.append((user_id, type, thread_id, payload, guard_run, future, stale))
    loop = _pub_loop
    gate = _pub_gate
    if loop is not None and gate is not None:
        def _wake():
            gate.set()
        try:
            loop.call_soon_threadsafe(_wake)
        except RuntimeError:
            pass  # loop closed during shutdown; stop_publisher owns draining


def _pub_drain():
    batch = []
    with _pub_lock:
        while _pub_queue and len(batch) < _PUB_BATCH:
            batch.append(_pub_queue.popleft())
    return batch


def _fail_futures(batch) -> None:
    for item in batch:
        future = item[5]
        if future is not None and not future.done():
            _resolve_future(future, None, error=True)


def _fail_stranded() -> None:
    """No committer can run: fail everything still queued so its waiters do not
    hang and a fallback cannot reorder those events after newer ones."""
    with _pub_lock:
        stranded = list(_pub_queue)
        _pub_queue.clear()
    _fail_futures(stranded)


def _commit_by_user(batch, last=frozenset()):
    """Each user's items in their own transaction, FIFO within the user, the
    users in ``last`` after everyone else."""
    groups: dict = {}
    for index, item in enumerate(batch):
        groups.setdefault(item[0], []).append(index)
    eids = [None] * len(batch)
    for user_id in sorted(groups, key=lambda user_id: user_id in last):
        indexes = groups[user_id]
        try:
            out = _commit_publications([batch[index] for index in indexes])
        except Exception:
            logger.exception("Event publication failed (%d items)", len(indexes))
            out = [_FAILED] * len(indexes)
        for index, eid in zip(indexes, out):
            eids[index] = eid
    return eids


def _commit_publications(batch):
    """One user's items in one transaction: their event ids (None for a
    dropped guard), or _DEFERRED for each when a lock conflict rolled it back."""
    eids = []
    committing = False
    try:
        with chat_tx.transaction() as conn:
            # Phase 1: every run guard BEFORE any cursor lock. Holding run
            # locks across the batch is safe (they are released only at
            # commit); acquiring a run row while holding a cursor row would
            # invert finish_run's lock order and deadlock under load.
            guards = list(dict.fromkeys(item[4] for item in batch if item[4] is not None))
            status = {}
            if guards:
                marks = ",".join(["%s"] * len(guards))
                rows = conn.native(f"SELECT id, status FROM chat_runs WHERE id IN ({marks}) FOR UPDATE WAIT {_PUB_LOCK_WAIT}",
                                   guards).fetchall()
                status = {row["id"]: row["status"] for row in rows}
            # A worker leg's progress also dies with the leg (stale): Stop and
            # Continue requeue the same run id, active again for the next leg.
            alive = [(guard_run is None or status.get(guard_run) in chat_tx.ACTIVE) and not (stale is not None and stale())
                     for _user_id, _type, _thread_id, _payload, guard_run, _future, stale in batch]
            # Phase 2: create or exclusively lock the cursor before allocating
            # any ids. Bound the upsert's wait without changing the pooled session.
            last = dict.fromkeys(item[0] for index, item in enumerate(batch) if alive[index])
            for user_id in last:
                conn.native("SET STATEMENT innodb_lock_wait_timeout=%s, lock_wait_timeout=%s FOR "
                            "INSERT INTO chat_event_cursors(user_id,`cursor`) VALUES(%s,0) "
                            "ON DUPLICATE KEY UPDATE `cursor`=`cursor`", (_PUB_LOCK_WAIT, _PUB_LOCK_WAIT, user_id))
            for index, (user_id, type, thread_id, payload, guard_run, _future, _stale) in enumerate(batch):
                if not alive[index]:
                    eids.append(None)
                    continue
                last[user_id] = chat_tx.event(conn, user_id, type, thread_id, payload, grouped=True)
                eids.append(last[user_id])
            for user_id, eid in last.items():
                chat_tx.advance_cursor(conn, user_id, eid)
            committing = True
    except Exception as exc:
        if committing:
            # It failed at or after COMMIT (a connection lost mid-commit), so
            # the batch may have landed: a retry would publish it again under
            # new ids, which clients cannot tell from new events.
            raise
        # MariaDB may pick the batch as a deadlock victim (1213) or time out a
        # lock wait (1205, after _PUB_LOCK_WAIT) even under a disciplined lock
        # order; the whole transaction rolled back, so the committer requeues
        # the items and retries them after the other users' events.
        if is_lock_conflict(exc):
            return [_DEFERRED] * len(batch)
        if len(batch) > 1:
            # One bad item (a payload that is not strict JSON, e.g. inf) must
            # not fail the rest: the batch rolled back, so commit item by
            # item, FIFO kept, failing only the bad ones (and holding back
            # everything after a deferred one with it).
            logger.warning("Event publication batch failed; committing its %d items one by one", len(batch))
            out = []
            for item in batch:
                if out and out[-1] is _DEFERRED:
                    out.append(_DEFERRED)
                    continue
                try:
                    out.extend(_commit_publications([item]))
                except Exception:
                    logger.exception("Event publication failed for %s", item[1])
                    out.append(_FAILED)
            return out
        raise
    return eids


_FAILED = object()
_DEFERRED = object()


def _hold_back(batch, eids, deferred) -> bool:
    """Requeue the batch's _DEFERRED items behind every other user's, each
    still ahead of its own user's later ones; fail a user's once they were
    requeued _PUB_DEFER_MAX rounds in a row. True when nothing went through."""
    stuck: dict = {}
    for index, item in enumerate(batch):
        if eids[index] is _DEFERRED:
            stuck.setdefault(item[0], []).append(index)
    for user_id in {item[0] for item in batch} - set(stuck):
        deferred.pop(user_id, None)
    held = []
    for user_id, indexes in stuck.items():
        deferred[user_id] = deferred.get(user_id, 0) + 1
        if deferred[user_id] == 1:
            logger.warning("Event publication for user %s waits on a row lock; requeueing %d items", user_id, len(indexes))
        if deferred[user_id] > _PUB_DEFER_MAX:
            logger.error("Event publication for user %s stayed locked out; failing %d items", user_id, len(indexes))
            del deferred[user_id]
            for index in indexes:
                eids[index] = _FAILED
        else:
            held.extend(indexes)
    if held:
        items = [batch[index] for index in sorted(held)]
        users = {item[0] for item in items}
        with _pub_lock:
            later = [item for item in _pub_queue if item[0] in users]
            others = [item for item in _pub_queue if item[0] not in users]
            _pub_queue.clear()
            _pub_queue.extend(others + items + later)
    return len(held) == len(batch)


async def _pub_committer():
    # Rounds in a row each user's oldest events were requeued.
    deferred: dict = {}
    while True:
        await _pub_gate.wait()
        _pub_gate.clear()
        while True:
            batch = _pub_drain()
            if not batch:
                if _pub_stopping:
                    return
                break
            eids = None
            error = None
            try:
                eids = await asyncio.to_thread(_commit_by_user, batch, frozenset(deferred))
            except asyncio.CancelledError:
                # Shutdown mid-batch: do not strand its waiters unobserved.
                _fail_futures(batch)
                raise
            except Exception as exc:  # noqa: BLE001 - surfaced to every waiter
                error = exc
                logger.exception("Event publication batch failed (%d items)", len(batch))
            if eids and _hold_back(batch, eids, deferred):
                # Nothing went through: an immediate retry meets the same
                # contention.
                await asyncio.sleep(random.uniform(0.02, 0.1))
            for index, (_user_id, _type, _thread_id, _payload, _guard_run, future, _stale) in enumerate(batch):
                if future is None or future.done() or (eids and eids[index] is _DEFERRED):
                    continue
                try:
                    if error is not None or (eids and eids[index] is _FAILED):
                        # Do not attach the active committer's traceback to an
                        # exception owned by another task; consumers may clear
                        # traceback frames while this coroutine is suspended.
                        future.set_exception(RuntimeError("event publication failed"))
                    else:
                        future.set_result(eids[index] if eids else None)
                except Exception:
                    # One bad future must not kill the committer: that strands
                    # the queue and every later waiter.
                    logger.exception("Failed to settle event publication future")


def publish(user_id, type, thread_id=None, payload=None, guard_run=None, future=None, stale=None):
    """Queue one event for group commit. Callers that need commit ordering
    pass an asyncio.Future (created on their loop) and await it. stale, a
    thread-safe test, drops the event when true at commit (a worker leg that
    lost its run).

    When the committer is not running (standalone scripts, tests, startup
    recovery), fall back to one direct tiny transaction instead of queueing
    into a drain that will never come.
    """
    if _pub_task is None or _pub_task.done() or _pub_gate is None:
        # A dead committer leaves its queue stranded; drain and fail it before
        # falling back so those waiters resolve and cannot reorder behind this
        # direct commit.
        _fail_stranded()
        try:
            eid = None
            with chat_tx.transaction() as conn:
                if stale is None or not stale():
                    eid = chat_tx.event(conn, user_id, type, thread_id, payload, guard_run=guard_run)
            if future is not None:
                _resolve_future(future, eid)
            return
        except Exception:
            if future is not None:
                _resolve_future(future, None, error=True)
            raise
    _publish_submit(user_id, type, thread_id, payload, guard_run=guard_run, future=future, stale=stale)


def _resolve_future(future, value, error=False):
    try:
        loop = future.get_loop()
    except Exception:
        return

    def _finish():
        if future.done():
            return
        if error:
            future.set_exception(RuntimeError("event publication failed"))
        else:
            future.set_result(value)

    try:
        loop.call_soon_threadsafe(_finish)
    except RuntimeError:
        pass  # caller's loop is gone; nothing is waiting
