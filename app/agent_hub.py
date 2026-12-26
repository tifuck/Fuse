"""In-process WebSocket hub for connector agents. One live socket per host."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import weakref
from uuid import uuid4

from starlette.websockets import WebSocketDisconnect

from . import hosts
from .hosts import HostError
from .security import limiter

logger = logging.getLogger(__name__)

_conns: dict[tuple[int, int], dict] = {}
_held: dict[tuple[int, int], dict] = {}
# Waiters for a host's socket, woken when it comes up. One event per waiter:
# an event never outlives its loop.
_online: dict[tuple[int, int], set[asyncio.Event]] = {}
_background: set[asyncio.Task] = set()
_cancel_replay: dict[tuple[int, int], dict[str, float]] = {}
CANCEL_REPLAY_SECONDS = 7_260.0  # max exec deadline (2 h background) + reconnect slack
CANCEL_REPLAY_CAP = 4096
# Only hellos for the same machine serialize. Removing its lock also
# invalidates any handshake still awaiting the token check or the socket.
_hello_locks: weakref.WeakValueDictionary[tuple[int, int], asyncio.Lock] = weakref.WeakValueDictionary()
_auth_slots: weakref.WeakValueDictionary[str, asyncio.Semaphore] = weakref.WeakValueDictionary()
MAX_INFLIGHT = 128
HELLO_TIMEOUT = 15.0
HELLO_SEND_TIMEOUT = 5.0
HELLO_IP_LIMIT = 300
RECONNECT_LIMIT = 60
# How long jobs in flight when a socket drops stay parked for the same
# connector process to come back with their results. It must outlast the
# connector noticing the dead link (ping 20 s + pong 15 s) plus its reconnect,
# or healthy long commands are failed and their cancel is replayed.
HOLD_SECONDS = 60.0
# A connector reconnects by itself after its socket drops or Fuse restarts,
# usually within seconds (backoff plus TLS). A call in that gap waits for it
# rather than failing "agent is offline" on a host that is back moments
# later: resumed runs make their first tool call right after boot, before
# any connector is back. Only that window waits; a host gone longer fails fast.
RECONNECT_WINDOW = 60.0
RECONNECT_WAIT = 12.0
_started_at: float | None = None
_dropped_at: dict[tuple[int, int], float] = {}
# Live machine stats (the chat's stats card): the connector samples only
# while someone watches, and stops LINGER seconds after the last one leaves
# (a tab switch or reload should not restart it).
STATS_MS = 2000
STATS_LINGER = 5.0
_stat_watch: dict[tuple[int, int], set[asyncio.Queue]] = {}
_stat_off: dict[tuple[int, int], asyncio.TimerHandle] = {}
RESULT_CHARS = 262_144  # transport budget, not the model's display budget
# Connector frame limit is 1 MiB. Measure encoded JSON bytes before sending.
MAX_PAYLOAD_CHARS = 900_000
# Interactive terminals (app/terminal.py). A pty_open job stays open until
# the shell exits; its bytes travel as binary frames [kind][12-char job
# id][payload], output routed here by job id without awaiting anyone.
PTY_OUT = 0x01
PTY_IN = 0x02
PTY_FRAME = 32 * 1024
PTY_UPDATE = "Update the connector on this machine to use the terminal (connector 1.12.0 or newer)."
_ptys: dict[tuple[int, int], dict[str, dict]] = {}
# Orphans: a PTY the connector still runs that no terminal owns (Fuse
# restarted, a close was lost). Hello lists them and frames for unknown ids
# are answered with one cancel per id per ORPHAN_CANCEL_SECONDS.
ORPHAN_HELLO_CAP = 16
ORPHAN_CANCEL_SECONDS = 5.0
_orphan_cancels: dict[tuple[int, int, str], float] = {}
_JOB_ID = re.compile(r"[0-9a-f]{12}")
# Jobs an earlier Fuse process started (attach) and jobs this one lets go of
# at shutdown (release): the connector keeps running both.
LOST = "service restarted"
HELLO_JOBS_CAP = 512
_released: set[str] = set()


class AgentError(HostError):
    pass


class Released(Exception):
    """Fuse is shutting down: nobody waits for this job any more, but its
    connector keeps it. Not an AgentError: nothing is cancelled for it."""


def mark_started() -> None:
    """App startup: every connector is reconnecting for the next minute."""
    global _started_at
    _started_at = time.monotonic()


def _reconnect_wait(key: tuple[int, int], timeout: float) -> float:
    """How long a call may wait for this host's socket to come back: the
    hold for parked jobs, else the reconnect window's wait, never longer
    than the call's own timeout."""
    now = time.monotonic()
    held = _held.get(key)
    if held is not None:
        left = held.get("until", now + HOLD_SECONDS) - now
        return min(max(0.0, left), RECONNECT_WAIT, max(1.0, float(timeout)))
    for since in (_dropped_at.get(key), _started_at):
        if since is not None and 0 <= now - since < RECONNECT_WINDOW:
            return min(RECONNECT_WAIT, max(1.0, float(timeout)))
    return 0.0


async def _await_socket(key: tuple[int, int], seconds: float) -> dict | None:
    deadline = time.monotonic() + seconds
    event = asyncio.Event()
    waiters = _online.setdefault(key, set())
    waiters.add(event)
    try:
        while True:
            event.clear()  # before the check: a socket that registers after it still wakes us
            rec = _conns.get(key)
            if rec is not None and not rec.get("closed"):
                return rec
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            try:
                await asyncio.wait_for(event.wait(), left)
            except asyncio.TimeoutError:
                return None
    finally:
        waiters.discard(event)
        if not waiters and _online.get(key) is waiters:
            _online.pop(key, None)


def _mark_online(key: tuple[int, int]) -> None:
    for event in _online.get(key, ()):
        event.set()


def is_online(user_id: int, host_id: int) -> bool:
    rec = _conns.get((int(user_id), int(host_id)))
    return bool(rec and rec.get("ws") is not None)


def connector_version(user_id: int, host_id: int) -> str:
    """The live socket's hello version (no DB read); "" when offline."""
    rec = _conns.get((int(user_id), int(host_id)))
    return str((rec or {}).get("ver") or "")


def has_cap(user_id: int, host_id: int, cap: str) -> bool:
    """Whether the live connector's hello listed this capability ("pty")."""
    rec = _conns.get((int(user_id), int(host_id)))
    return bool(rec and not rec.get("closed") and cap in rec.get("caps", ()))


def shells(user_id: int, host_id: int) -> tuple[str, ...] | None:
    """The shells a live Windows connector reported; None when unknown."""
    rec = _conns.get((int(user_id), int(host_id)))
    return (rec or {}).get("shells")


def _listed_jobs(msg: dict) -> set[str]:
    """The jobs a hello says its connector still holds: queued, running, or
    ended with a result not sent yet. None from a connector before 1.18.0."""
    jobs = msg.get("jobs")
    return {i for i in jobs[:HELLO_JOBS_CAP] if isinstance(i, str)} if isinstance(jobs, list) else set()


def _names(value) -> tuple[str, ...] | None:
    if not isinstance(value, list):
        return None
    return tuple(str(v)[:32] for v in value[:16] if isinstance(v, str))


async def disconnect(user_id: int, host_id: int, reason: str = "disabled") -> None:
    key = (int(user_id), int(host_id))
    _hello_locks.pop(key, None)
    rec = _conns.pop(key, None)
    held = _held.pop(key, None)
    _dropped_at.pop(key, None)
    if rec is not None:
        await _finish_rec(rec, reason)
    if held is not None:
        task = held.get("task")
        if task is not None:
            task.cancel()
        for job_id in held.get("pending") or {}:
            _remember_cancel(key, job_id)
        _fail_pending(held.get("pending") or {})
    if rec is not None or held is not None:
        await _mark_offline(key, (rec or {}).get("hello"))


async def _mark_offline(key: tuple[int, int], hello: asyncio.Task | None) -> None:
    """Publish a machine whose socket went as offline, unless it is back."""
    try:
        # The hello bookkeeping marks the host online: let it land first, or
        # a quick drop would leave it "online". It may itself be the caller.
        if hello is not None and not hello.done() and hello is not asyncio.current_task():
            await asyncio.wait([hello])
        if key not in _conns:
            await asyncio.to_thread(hosts.mark_agent_offline, *key)
    except Exception:
        logger.exception("mark agent offline failed")


async def close_user(user_id: int) -> None:
    uid = int(user_id)
    for k in [k for k in _hello_locks if k[0] == uid]:
        _hello_locks.pop(k, None)
    keys = [k for k in _conns if k[0] == uid]
    recs = [_conns.pop(k) for k in keys]
    held_keys = [k for k in _held if k[0] == uid]
    held = [_held.pop(k) for k in held_keys]
    for k in [k for k in _dropped_at if k[0] == uid]:
        _dropped_at.pop(k, None)
    await _finish_connections(recs, "logout")
    for rec in held:
        task = rec.get("task")
        if task is not None:
            task.cancel()
        for job_id in rec.get("pending") or {}:
            _remember_cancel((rec["user_id"], rec["host_id"]), job_id)
        _fail_pending(rec.get("pending") or {})


async def drain() -> None:
    _hello_locks.clear()
    recs = list(_conns.values())
    _conns.clear()
    held = list(_held.values())
    _held.clear()
    await _finish_connections(recs, "shutdown")
    for rec in held:
        task = rec.get("task")
        if task is not None:
            task.cancel()
        _fail_pending(rec.get("pending") or {})


_RESTARTED = "connector restarted; remote outcome is unknown"


def _same_process(prev: dict | None, inst: str) -> bool:
    """False when both sessions name their connector process (hello `inst`)
    and they differ: a restarted connector can never answer the old jobs."""
    before = str((prev or {}).get("inst") or "")
    return not (before and inst and before != inst)


def _fail_pending(pending: dict, reason: str = "agent is offline") -> None:
    for fut in list(pending.values()):
        if not fut.done():
            fut.set_exception(AgentError(reason))
    pending.clear()


async def _close_ws(ws, reason: str) -> None:
    if ws is None:
        return
    try:
        async with asyncio.timeout(1):
            await ws.send_json({"v": 1, "t": "bye", "reason": reason})
    except Exception:
        pass
    try:
        async with asyncio.timeout(1):
            await ws.close()
    except Exception:
        pass


async def _cancel_pending(ws, pending: dict) -> None:
    """Best-effort cancel frames so remote execs don't run orphaned."""
    if ws is None:
        return
    try:
        async with asyncio.timeout(2):
            for job_id in list(pending):
                await ws.send_json({"v": 1, "t": "cancel", "id": job_id})
    except Exception:
        return


async def _finish_connections(recs: list[dict], reason: str) -> None:
    slots = asyncio.Semaphore(16)

    async def finish(rec):
        async with slots:
            await _finish_rec(rec, reason)

    await asyncio.gather(*(finish(rec) for rec in recs))


async def _finish_rec(rec: dict, reason: str) -> None:
    pending = rec.get("pending") or {}
    key = (rec["user_id"], rec["host_id"])
    for job_id in pending:
        _remember_cancel(key, job_id)
    await _cancel_pending(rec.get("ws"), pending)
    _fail_pending(pending, "agent is offline")
    await _close_ws(rec.get("ws"), reason)


def _hold_pending(key: tuple[int, int], pending: dict, chunks=None, inst: str = "") -> None:
    if not pending:
        return
    rec = {"pending": dict(pending), "chunks": {k: v for k, v in (chunks or {}).items() if k in pending}, "task": None,
           "user_id": key[0], "host_id": key[1], "inst": inst, "until": time.monotonic() + HOLD_SECONDS}
    pending.clear()
    # No await between unpublishing the socket and parking its jobs: a
    # replacement can immediately receive results as soon as hello_ok lands.
    old = _held.get(key)
    _held[key] = rec
    if old:
        _fail_pending(old.get("pending") or {})
        task = old.get("task")
        if task is not None:
            task.cancel()
    rec["task"] = asyncio.create_task(_expire_held(key, rec))


async def _expire_held(key: tuple[int, int], rec: dict) -> None:
    try:
        await asyncio.sleep(HOLD_SECONDS)
    except asyncio.CancelledError:
        return
    async with _hello_locks.setdefault(key, asyncio.Lock()):
        cur = _held.get(key)
        if cur is not rec:
            return
        live = _conns.get(key)
        parked = rec.get("pending") or {}
        rec["pending"] = {}
        _held.pop(key, None)
        if live is not None:
            live.setdefault("pending", {}).update(parked)
            live.setdefault("chunks", {}).update(rec["chunks"])
            return
    _fail_pending({job_id: parked.pop(job_id) for job_id in rec.get("attach", ()) if job_id in parked}, LOST)
    for job_id in parked:
        _remember_cancel(key, job_id)
    _fail_pending(parked, "agent connection lost; remote outcome is unknown")
    try:
        await asyncio.to_thread(hosts.mark_agent_offline, *key)
    except Exception:
        logger.exception("mark expired agent offline failed")


def _take_held(key: tuple[int, int]) -> dict:
    rec = _held.pop(key, None)
    if rec is None:
        return {}
    task = rec.get("task")
    if task is not None:
        task.cancel()
    return rec.get("pending") or {}


async def attach(user_id: int, host_id: int, job_id: str, on_chunk, on_attached) -> dict:
    """Wait for a job an earlier Fuse process started, as call() would have.

    The job is registered before the first await, so recovery at boot is ahead
    of every connector. The connector's next hello must list it ("jobs"): one
    it does not hold, and one whose connector stays away for HOLD_SECONDS, is
    lost. From that hello on (on_attached()) it is a job like any other."""
    key = (int(user_id), int(host_id))
    if key in _conns:
        raise AgentError(LOST)
    rec = _held.get(key)
    if rec is None:
        rec = _held[key] = {"pending": {}, "chunks": {}, "user_id": key[0], "host_id": key[1], "inst": "",
                            "until": time.monotonic() + HOLD_SECONDS}
        rec["task"] = asyncio.create_task(_expire_held(key, rec))
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    rec["pending"][job_id] = fut
    rec["chunks"][job_id] = on_chunk
    rec.setdefault("attach", {})[job_id] = on_attached
    try:
        return await fut
    except asyncio.CancelledError:
        await cancel(user_id, host_id, job_id)
        raise
    finally:
        for owner in (rec, _conns.get(key), _held.get(key)):
            if owner is not None:
                owner.get("pending", {}).pop(job_id, None)
                owner.get("chunks", {}).pop(job_id, None)


def release(job_ids) -> set[str]:
    """Shutdown: end the wait for these jobs (Released) and leave them running
    on their connector. Returns the ones that were sent."""
    sent = set()
    for owner in (*_conns.values(), *_held.values()):
        for job_id in job_ids:
            fut = owner.get("pending", {}).get(job_id)
            if fut is None:
                continue
            sent.add(job_id)
            if not fut.done():
                _released.add(job_id)
                fut.set_exception(Released())
    return sent


async def call(user_id: int, host_id: int, op: str, args: dict | None = None, timeout: float = 30.0, on_chunk=None,
               job_id: str | None = None) -> dict:
    """job_id: the id the caller knows the job by, so it can attach() to it
    after a restart; made up when it has none."""
    key = (int(user_id), int(host_id))
    rec = _conns.get(key)
    if rec is None or rec.get("closed"):
        wait = _reconnect_wait(key, timeout)
        rec = await _await_socket(key, wait) if wait > 0 else None
        if rec is None:
            raise AgentError("agent is offline")
    pending = rec.setdefault("pending", {})
    if len(pending) >= MAX_INFLIGHT:
        raise AgentError("agent is busy")
    job_id = job_id or uuid4().hex[:12]
    payload = {}
    if isinstance(args, dict):
        payload.update(args)
    payload.update({"v": 1, "t": "job", "id": job_id, "op": op})
    try:
        # Match Starlette's compact UTF-8 serialization (ensure_ascii=False).
        wire = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        if len(wire.encode("utf-8")) > MAX_PAYLOAD_CHARS:
            raise AgentError("payload too large")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise AgentError("payload is not serializable") from exc
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    pending[job_id] = fut
    chunks = rec.setdefault("chunks", {})
    if on_chunk is not None:
        chunks[job_id] = on_chunk
    try:
        async with asyncio.timeout(max(1.0, float(timeout))):
            try:
                await rec["ws"].send_text(wire)
            except Exception as exc:
                raise AgentError("agent is offline; remote outcome is unknown") from exc
            return await fut
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        await cancel(user_id, host_id, job_id)
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise AgentError("agent timed out") from exc
    except AgentError:
        await cancel(user_id, host_id, job_id)
        raise
    finally:
        # Reconnect transfers futures into a different pending dictionary.
        pending.pop(job_id, None)
        chunks.pop(job_id, None)
        for owner in (_conns.get(key), _held.get(key)):
            if owner is not None:
                owner.get("pending", {}).pop(job_id, None)
                owner.get("chunks", {}).pop(job_id, None)
        if not fut.done():
            fut.cancel()


def _remember_cancel(key: tuple[int, int], job_id: str) -> None:
    now = time.monotonic()
    for owner, jobs in list(_cancel_replay.items()):
        for ident, expires in list(jobs.items()):
            if expires <= now:
                jobs.pop(ident, None)
        if not jobs:
            _cancel_replay.pop(owner, None)
    if sum(map(len, _cancel_replay.values())) >= CANCEL_REPLAY_CAP:
        owner = next(iter(_cancel_replay))
        jobs = _cancel_replay[owner]
        jobs.pop(next(iter(jobs)))
        if not jobs:
            _cancel_replay.pop(owner)
    _cancel_replay.setdefault(key, {})[job_id] = now + CANCEL_REPLAY_SECONDS


async def cancel(user_id: int, host_id: int, job_id: str) -> None:
    key = (int(user_id), int(host_id))
    _remember_cancel(key, job_id)
    rec = _conns.get(key)
    if rec is None:
        return
    try:
        async with asyncio.timeout(1):
            await rec["ws"].send_json({"v": 1, "t": "cancel", "id": job_id})
    except Exception:
        pass


async def open_pty(user_id: int, host_id: int, *, cols: int, rows: int, cwd: str = "", shell: str = "",
                   on_output, timeout: float = 30.0) -> dict:
    """Start an interactive shell on the connector (job op pty_open) and
    return once it runs: {"id", "shell", "pid", "done"}. "done" is the job's
    result future: it resolves when the shell exits, or fails with AgentError
    when the connector goes away for good. Output bytes go to
    on_output(bytes), called inline in the receive loop: it must not block.
    Unlike call(), nothing here ends the job; close_pty() does."""
    key = (int(user_id), int(host_id))
    rec = _conns.get(key)
    if rec is None or rec.get("closed"):
        raise AgentError("agent is offline", 409)
    if "pty" not in rec.get("caps", ()):
        raise AgentError(PTY_UPDATE, 409)
    pending = rec.setdefault("pending", {})
    if len(pending) >= MAX_INFLIGHT:
        raise AgentError("agent is busy", 429)
    job_id = uuid4().hex[:12]
    loop = asyncio.get_running_loop()
    done: asyncio.Future = loop.create_future()
    ready: asyncio.Future = loop.create_future()
    pending[job_id] = done
    _ptys.setdefault(key, {})[job_id] = {"out": on_output, "ready": ready, "done": done}
    done.add_done_callback(lambda _fut: _forget_pty(key, job_id))
    payload = {"v": 1, "t": "job", "id": job_id, "op": "pty_open", "cols": int(cols), "rows": int(rows),
               "cwd": str(cwd or ""), "shell": str(shell or "")}
    try:
        async with asyncio.timeout(max(1.0, float(timeout))):
            try:
                await rec["ws"].send_json(payload)
            except Exception as exc:
                raise AgentError("agent is offline", 409) from exc
            await asyncio.wait({ready, done}, return_when=asyncio.FIRST_COMPLETED)
    except (asyncio.TimeoutError, asyncio.CancelledError, AgentError) as exc:
        await close_pty(user_id, host_id, job_id, wait=0)
        if isinstance(exc, asyncio.TimeoutError):
            raise AgentError("agent timed out") from exc
        raise
    if not ready.done():
        result = done.result()  # AgentError when the connector went away
        raise AgentError(_clip(result.get("error"))[:300] or "the shell did not start", 502)
    info = ready.result()
    return {"id": job_id, "shell": info["shell"], "pid": info["pid"], "done": done}


def _forget_pty(key: tuple[int, int], job_id: str) -> None:
    jobs = _ptys.get(key)
    if jobs is not None:
        jobs.pop(job_id, None)
        if not jobs:
            _ptys.pop(key, None)


async def close_pty(user_id: int, host_id: int, job_id: str, wait: float = 5.0) -> None:
    """Kill a terminal's shell (cancel; the connector answers with the job's
    result). A connector that never answers is forgotten after `wait`."""
    key = (int(user_id), int(host_id))
    await cancel(user_id, host_id, job_id)
    entry = (_ptys.get(key) or {}).get(job_id)
    if entry is None:
        return
    done = entry["done"]
    if wait > 0:
        with contextlib.suppress(asyncio.TimeoutError, AgentError):
            await asyncio.wait_for(asyncio.shield(done), wait)
    for owner in (_conns.get(key), _held.get(key)):
        if owner is not None:
            owner.get("pending", {}).pop(job_id, None)
    if not done.done():
        done.set_exception(AgentError("terminal closed"))
        done.exception()  # retrieved: nobody else waits on a forgotten job
    _forget_pty(key, job_id)


async def _send_pty(user_id: int, host_id: int, message) -> bool:
    key = (int(user_id), int(host_id))
    rec = _conns.get(key)
    if rec is None or rec.get("closed"):
        return False
    try:
        async with asyncio.timeout(5):
            if isinstance(message, bytes):
                await rec["ws"].send_bytes(message)
            else:
                await rec["ws"].send_json(message)
    except Exception:
        return False
    # A send on a socket replaced mid-frame has an unknown outcome. Never
    # continue a multi-frame paste on the replacement.
    return _conns.get(key) is rec and not rec.get("closed")


async def pty_input(user_id: int, host_id: int, job_id: str, data: bytes) -> bool:
    """Keystrokes for a terminal, in frames of at most PTY_FRAME bytes.
    False when the connector is not there to take them."""
    head = bytes([PTY_IN]) + job_id.encode("ascii")
    for start in range(0, len(data), PTY_FRAME):
        if not await _send_pty(user_id, host_id, head + data[start:start + PTY_FRAME]):
            return False
    return True


async def pty_resize(user_id: int, host_id: int, job_id: str, cols: int, rows: int) -> bool:
    return await _send_pty(user_id, host_id, {"v": 1, "t": "pty_resize", "id": job_id, "cols": int(cols), "rows": int(rows)})


async def pty_ack(user_id: int, host_id: int, job_id: str, n: int) -> bool:
    """Credit for n output bytes: the connector stops reading the PTY while
    more than its window is unacked."""
    return await _send_pty(user_id, host_id, {"v": 1, "t": "pty_ack", "id": job_id, "n": int(n)})


def _is_orphan(rec: dict, job_id: str) -> bool:
    """A well-formed job id that is neither a live terminal nor any pending
    job (a replaced socket's jobs live on in the session that replaced it)."""
    key = (rec["user_id"], rec["host_id"])
    if not _JOB_ID.fullmatch(job_id) or job_id in (_ptys.get(key) or {}) or job_id in _released:
        return False
    return not any(job_id in (owner.get("pending") or {}) for owner in (rec, _conns.get(key), _held.get(key)) if owner)


def _cancel_orphan(rec: dict, job_id: str) -> None:
    """One cancel for a PTY nobody owns, at most once per id per
    ORPHAN_CANCEL_SECONDS however many frames it sends. Never awaits."""
    now = time.monotonic()
    mark = (rec["user_id"], rec["host_id"], job_id)
    if now - _orphan_cancels.get(mark, -ORPHAN_CANCEL_SECONDS) < ORPHAN_CANCEL_SECONDS:
        return
    if len(_orphan_cancels) >= CANCEL_REPLAY_CAP:
        for old, at in list(_orphan_cancels.items()):
            if now - at >= ORPHAN_CANCEL_SECONDS:
                _orphan_cancels.pop(old, None)
        if len(_orphan_cancels) >= CANCEL_REPLAY_CAP:
            return
    _orphan_cancels[mark] = now
    _spawn(_cancel_pending(rec.get("ws"), {job_id: None}))


def _pty_output(rec: dict, frame: bytes) -> None:
    """A binary frame from the connector. Anything malformed (short, another
    kind, a bad id, an empty or oversized payload) is skipped like bad JSON;
    output for a PTY no terminal owns is answered with a cancel."""
    if len(frame) < 13 or frame[0] != PTY_OUT:
        return
    try:
        job_id = frame[1:13].decode("ascii")
    except UnicodeDecodeError:
        return
    entry = (_ptys.get((rec["user_id"], rec["host_id"])) or {}).get(job_id)
    if entry is None:
        if _is_orphan(rec, job_id):
            _cancel_orphan(rec, job_id)
        return
    if len(frame) == 13 or len(frame) - 13 > PTY_FRAME:
        return
    try:
        entry["out"](frame[13:])
    except Exception:
        logger.debug("pty output callback failed", exc_info=True)


def _pty_ok(rec: dict, data: dict) -> None:
    job_id = str(data.get("id") or "")
    entry = (_ptys.get((rec["user_id"], rec["host_id"])) or {}).get(job_id)
    if entry is None:
        if _is_orphan(rec, job_id):
            _cancel_orphan(rec, job_id)
        return
    if entry["ready"].done():
        return
    shell = data.get("shell")
    entry["ready"].set_result({"shell": shell[:200] if isinstance(shell, str) else "", "pid": _num(data.get("pid"))})


def _exit_code(value) -> int | None:
    """The connector's exit status; anything that is not an integer (1e999,
    a string) is unknown rather than a crash further down."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():  # inf and nan are not
        return int(value)
    return None


def _num(value, cap=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value < 2**63:
        return None
    return min(value, cap) if cap is not None else value


def _pair(value, size=2):
    if not isinstance(value, list) or len(value) != size:
        return None
    nums = [_num(v) for v in value]
    return None if None in nums else nums


def _stats_frame(data: dict) -> dict | None:
    """A connector's stats frame, checked and rebuilt: only known fields of
    the right shape reach the browser."""
    cpu, mem, net = _num(data.get("cpu"), 100), _pair(data.get("mem")), _pair(data.get("net"))
    if cpu is None or mem is None or net is None:
        return None
    frame = {"cpu": cpu, "mem": mem, "net": net}
    disk, vol = _pair(data.get("disk"), 3), _pair(data.get("vol"))
    if disk is not None:
        frame["disk"] = [min(disk[0], 100), disk[1], disk[2]]
    if vol is not None:
        frame["vol"] = vol
    return frame


def _offer(queue: asyncio.Queue, item) -> None:
    """Newest wins: a watcher that fell behind gets the latest sample only."""
    try:
        queue.get_nowait()
    except asyncio.QueueEmpty:
        pass
    queue.put_nowait(item)


async def _send_stats(key: tuple[int, int], on: bool) -> None:
    rec = _conns.get(key)
    if rec is None or rec.get("closed"):
        return
    msg = {"v": 1, "t": "stats", "on": on}
    if on:
        msg["ms"] = STATS_MS
    else:
        rec.pop("stats", None)  # the next watcher must not see an old sample
    try:
        async with asyncio.timeout(2):
            await rec["ws"].send_json(msg)
    except Exception:
        pass


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


@contextlib.asynccontextmanager
async def watch_stats(user_id: int, host_id: int):
    """Yields a queue of this host's stats samples while the caller watches.
    The first watcher turns the connector's sampling on; the last one
    leaving turns it off after STATS_LINGER."""
    key = (int(user_id), int(host_id))
    queue: asyncio.Queue = asyncio.Queue(maxsize=1)
    watchers = _stat_watch.setdefault(key, set())
    pending_off = _stat_off.pop(key, None)
    if pending_off is not None:
        pending_off.cancel()  # still sampling: nothing to turn on
    elif not watchers:
        await _send_stats(key, True)
    watchers.add(queue)
    last = (_conns.get(key) or {}).get("stats")
    if last is not None:
        _offer(queue, last)
    try:
        yield queue
    finally:
        watchers.discard(queue)
        if not watchers and _stat_watch.get(key) is watchers:
            _stat_watch.pop(key, None)

            def off():
                _stat_off.pop(key, None)
                if key not in _stat_watch:
                    _spawn(_send_stats(key, False))

            _stat_off[key] = asyncio.get_running_loop().call_later(STATS_LINGER, off)


def _clip(text) -> str:
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    return _utf8(text[:RESULT_CHARS])


def _utf8(text: str) -> str:
    return text.encode("utf-8", "replace").decode("utf-8")


def hello_blocked(ip: str) -> bool:
    return limiter.retry_after(f"agent-ws-bad:{ip}", HELLO_IP_LIMIT, 60) > 0


async def handle_socket(ws, *, hello_timeout: float = HELLO_TIMEOUT, ip: str = "") -> None:
    """First text frame is hello (code or token). Then job/res until close."""
    async def reject(code: int, err: dict | None = None) -> None:
        if ip and not limiter.allow(f"agent-ws-bad:{ip}", HELLO_IP_LIMIT, 60):
            code = 4429
        elif err:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(HELLO_SEND_TIMEOUT):
                    await ws.send_json(err)
        await ws.close(code=code)

    try:
        raw = await asyncio.wait_for(ws.receive_text(), timeout=hello_timeout)
    except Exception:
        await reject(4408)
        return
    try:
        msg = json.loads(raw)
    except (ValueError, RecursionError):  # ValueError: JSONDecodeError and over-long integers
        await reject(4400)
        return
    if not isinstance(msg, dict) or msg.get("t") != "hello":
        await reject(4400)
        return
    # Limit concurrent DB probes from one IP. Otherwise a burst of bad
    # tokens could all pass the failure check before one lookup returns.
    try:
        async with _auth_slots.setdefault(ip, asyncio.Semaphore(16)):
            if ip and hello_blocked(ip):
                raise AgentError("too many handshakes", 429)
            user_id, host_id, alias, minted, paired = await _hello(msg, ip)
    except HostError as exc:
        if exc.status_code == 429:
            await ws.close(code=4429)
            return
        err = {"v": 1, "t": "hello_err", "error": exc.detail}
        if exc.status_code == 401:
            # Connectors back off slowly on auth failures; the code spares
            # them guessing from the wording.
            err["code"] = "auth"
        if getattr(exc, "revoked", False):
            # No machine has this token any more: the connector may forget it.
            err["revoked"] = True
        await reject(4401 if exc.status_code == 401 else 4400, err)
        return
    if ip and not minted and not limiter.allow(f"agent-reconnect:{user_id}:{host_id}", RECONNECT_LIMIT, 60):
        await ws.close(code=4429)
        return
    hello_ok = {"v": 1, "t": "hello_ok", "host_id": host_id, "alias": alias}
    if minted:
        hello_ok["token"] = minted
    if paired.get("dead"):
        hello_ok["dead"] = paired["dead"]

    async def send_hello() -> None:
        try:
            async with asyncio.timeout(HELLO_SEND_TIMEOUT):
                await ws.send_json(hello_ok)
        except Exception:
            code = str(msg.get("code") or "")
            if paired.get("reused"):
                # The machine existed before this pairing: keep it, reopen the code.
                try:
                    await asyncio.to_thread(hosts.reopen_pairing, user_id, code)
                except Exception:
                    logger.exception("Could not reopen pairing for host %s", host_id)
            elif minted:
                # hello_ok carried the only copy of the device token: undo the
                # pairing so the connector can retry with the same install code.
                try:
                    await asyncio.to_thread(hosts.undo_pairing, user_id, host_id, code)
                except Exception:
                    logger.exception("Could not undo pairing for host %s", host_id)
            raise

    if paired.get("reused"):
        # This installer socket must not replace the machine's live connector.
        await send_hello()
        await ws.close()
        return
    key = (int(user_id), int(host_id))
    inst = str(msg.get("inst") or "")[:64]
    version = str(msg.get("ver") or msg.get("version") or "")
    rec = {"ws": ws, "pending": {}, "user_id": int(user_id), "host_id": int(host_id), "inst": inst, "ver": version[:32],
           "caps": frozenset(_names(msg.get("caps")) or ()), "shells": _names(msg.get("shells"))}
    orphaned: dict = {}
    lost: dict = {}
    token = minted or str(msg.get("token") or "").strip()
    gate = _hello_locks.setdefault(key, asyncio.Lock())
    async with gate:
        current = await asyncio.to_thread(hosts.agent_token_current, user_id, host_id, hosts.token_hash(token))
        if current and _hello_locks.get(key) is gate:
            await send_hello()
        # A revoke can finish during either await. Check the same gate again
        # and publish without yielding, including the transfer of held jobs.
        if current and _hello_locks.get(key) is gate:
            old = _conns.pop(key, None)
            held = _held.get(key)
            if held:
                rec.setdefault("chunks", {}).update(held.get("chunks") or {})
            taken, listed = _take_held(key), _listed_jobs(msg)
            for job_id, on_attached in (held or {}).get("attach", {}).items():
                if job_id in taken and job_id in listed:
                    on_attached()
                elif job_id in taken:
                    rec["chunks"].pop(job_id, None)
                    lost[job_id] = taken.pop(job_id)
            (rec["pending"] if _same_process(held, inst) else orphaned).update(taken)
            _conns[key] = rec
            _dropped_at.pop(key, None)
        else:
            rec = None
    if rec is None:
        await _close_ws(ws, "disabled")
        return
    _mark_online(key)
    if old is not None:
        (rec["pending"] if _same_process(old, inst) else orphaned).update(old.get("pending") or {})
        rec.setdefault("chunks", {}).update(old.get("chunks") or {})
        old.get("pending", {}).clear()
        _spawn(_close_ws(old.get("ws"), "replaced"))
    _fail_pending(orphaned, _RESTARTED)
    _fail_pending(lost, LOST)
    # Bookkeeping DB writes run beside the receive loop: results for jobs
    # sent the moment the socket is registered must not wait on them.
    task = rec["hello"] = asyncio.create_task(_after_hello(user_id, host_id, msg))
    _background.add(task)
    task.add_done_callback(_background.discard)
    try:
        # Sent beside the receive loop: results for jobs routed here the
        # moment the socket registered must not wait behind these writes.
        replay = _cancel_replay.get(key, {})
        listed = msg.get("ptys") if isinstance(msg.get("ptys"), list) else []
        orphans = {str(i): None for i in listed[:ORPHAN_HELLO_CAP] if isinstance(i, str) and _is_orphan(rec, i)}
        _spawn(_cancel_pending(ws, {i: None for i, deadline in replay.items() if deadline > time.monotonic()} | orphans))
        if _stat_watch.get(key) or key in _stat_off:
            _spawn(_send_stats(key, True))  # a connector forgets its sampling when its session ends
        while True:
            message = await ws.receive()
            if message.get("type") == "websocket.disconnect":
                raise WebSocketDisconnect(message.get("code") or 1000)
            if message.get("bytes") is not None:
                _pty_output(rec, message["bytes"])
                continue
            text = message.get("text")
            if text is None:
                continue
            try:
                data = json.loads(text)
            except (ValueError, RecursionError):
                continue
            if not isinstance(data, dict):
                continue
            kind = data.get("t")
            if kind == "pong":
                continue
            if kind == "ping":
                await ws.send_json({"v": 1, "t": "pong"})
                continue
            if kind == "stats":
                frame = _stats_frame(data)
                # Kept only while sampling is wanted: one in flight at the off would be stale.
                if frame is not None and (key in _stat_watch or key in _stat_off):
                    rec["stats"] = frame
                    for queue in _stat_watch.get(key, ()):
                        _offer(queue, frame)
                continue
            if kind == "pty_ok":
                _pty_ok(rec, data)
                continue
            if kind == "chunk":
                job_id = str(data.get("id") or "")
                cb = rec.get("chunks", {}).get(job_id)
                if cb is not None:
                    try:
                        cb(_utf8(str(data.get("stream") or "out")), _utf8(str(data.get("data") or "")))
                    except Exception:
                        logger.debug("agent chunk callback failed", exc_info=True)
                elif _is_orphan(rec, job_id):
                    # Output for an exec no call owns (Fuse restarted under it):
                    # stop it instead of letting it run to its deadline unseen.
                    _cancel_orphan(rec, job_id)
                continue
            if kind != "res":
                continue
            job_id = str(data.get("id") or "")
            replay = _cancel_replay.get(key)
            if replay is not None:
                replay.pop(job_id, None)  # terminal result acknowledges remote completion
                if not replay:
                    _cancel_replay.pop(key, None)
            fut = rec["pending"].pop(job_id, None)
            if fut is None:
                # A replaced socket still delivers what it read before its
                # close; its jobs moved to the session that replaced it.
                for owner in (_conns.get(key), _held.get(key)):
                    if owner is not None and owner is not rec:
                        fut = owner.get("pending", {}).pop(job_id, None)
                        if fut is not None:
                            break
            if fut is None or fut.done():
                continue
            fut.set_result(
                {
                    "ok": bool(data.get("ok")),
                    "exit": _exit_code(data.get("exit")),
                    "out": _clip(data.get("out")),
                    "err": _clip(data.get("err")),
                    "error": _clip(data.get("error")),
                    "timeout": bool(data.get("timeout")),
                    "termination_confirmed": data.get("termination_confirmed") is True,
                    "truncated": bool(data.get("truncated")) or any(
                        isinstance(data.get(field), str) and len(data[field]) > RESULT_CHARS
                        for field in ("out", "err")
                    ),
                    # Absence is legacy/unknown, never evidence of completeness.
                    "output_complete": data.get("truncated") in (False, 0) and all(
                        not isinstance(data.get(field), str) or len(data[field]) <= RESULT_CHARS
                        for field in ("out", "err")
                    ),
                }
            )
    except Exception as exc:
        if isinstance(exc, WebSocketDisconnect):
            logger.debug("agent socket ended", exc_info=True)
        else:
            # Not a normal disconnect: a handler bug would otherwise look
            # exactly like the connector going away.
            logger.exception("agent socket loop failed")
    finally:
        # Mark before the pending leftover is handed off: a record whose
        # receive loop ended must not accept new jobs while awaiting cleanup.
        rec["closed"] = True
        current = _conns.get(key)
        if current is rec:
            _conns.pop(key, None)
            _dropped_at[key] = time.monotonic()
            leftover = rec.get("pending") or {}
            rec["pending"] = {}
            if leftover:
                # Connector workers retain results across transient reconnects.
                _hold_pending(key, leftover, rec.get("chunks"), inst)
            else:
                await _mark_offline(key, task)


async def _after_hello(user_id: int, host_id: int, msg: dict) -> None:
    try:
        await asyncio.to_thread(
            hosts.touch_agent,
            user_id,
            host_id,
            version=str(msg.get("ver") or msg.get("version") or ""),
            hostname=str(msg.get("hostname") or ""),
            username=str(msg.get("user") or msg.get("username") or ""),
            os_name=str(msg.get("os") or ""),
            arch=str(msg.get("arch") or ""),
        )
    except HostError as exc:
        if exc.status_code == 404:
            # Removed or disabled after the token check: that disconnect may
            # have run before this socket registered, so close it here.
            await disconnect(user_id, host_id, "disabled")
            return
        logger.exception("record agent hello failed")
    except Exception:
        logger.exception("record agent hello failed")
    try:
        await asyncio.to_thread(hosts.enable_coding_if_off, user_id)
    except Exception:
        logger.exception("enable coding after agent hello failed")


async def _hello(msg: dict, ip: str) -> tuple[int, int, str, str, dict]:
    code = str(msg.get("code") or "").strip()
    token = str(msg.get("token") or "").strip()
    meta = {
        "hostname": msg.get("hostname") or "",
        "username": msg.get("user") or msg.get("username") or "",
        "ver": msg.get("ver") or msg.get("version") or "",
        "os": msg.get("os") or "",
        "arch": msg.get("arch") or "",
    }
    if code:
        if ip and not limiter.allow(f"agent-ws:{ip}", HELLO_IP_LIMIT, 60):
            raise AgentError("too many pairing attempts", 429)
        view, minted = await asyncio.to_thread(hosts.redeem_pairing, code, meta, msg.get("have"))
        return int(view["user_id"]), int(view["id"]), view["alias"], minted, view
    if token:
        row = await asyncio.to_thread(hosts.host_by_device_token, token)
        if row is None:
            exc = AgentError("invalid token", 401)
            exc.revoked = not await asyncio.to_thread(hosts.device_token_known, token)
            raise exc
        return int(row["user_id"]), int(row["id"]), row["alias"], "", {}
    raise AgentError("install code or token required", 401)
