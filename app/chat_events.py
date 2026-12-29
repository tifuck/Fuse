"""Authenticated, replayable WebSocket observations; commands remain CSRF-protected HTTP."""
import asyncio
import itertools
import logging
import re
import time
from collections import defaultdict
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from . import accounts, chat_store, db, static_assets

logger = logging.getLogger(__name__)
router = APIRouter()
_subscribers = defaultdict(dict)
_loop = None
_closing = False
MAX_CONNECTIONS_PER_USER = 8
EVENT_BATCH = 64
# A view switch resends from at most this many of the user's events.
VIEW_REPLAY_MAX = 512
# Per user, the generation of its latest wake; a read started since then is
# current for every socket that wakes now, so they share it (_events_after).
_wakes = {}
_wake_gen = itertools.count(1)
_reads = {}
# Per user, each socket's view: the thread its page shows, whether that page
# is in front of its user ("active": visible and focused) and when the
# socket last answered ("seen"). app/push.py sends no Web Push while one is.
_views = defaultdict(dict)
# Pings go out every 15 s: a socket silent for longer is a sleeping laptop
# whose window was focused, not someone looking.
PRESENT_STALE_S = 45


def present(uid, thread_id=None) -> bool:
    """Whether one of uid's pages is in front of them now: any page, or with
    thread_id, one showing that thread (its public id)."""
    now = time.monotonic()
    return any(
        view.get("active") and now - view["seen"] < PRESENT_STALE_S
        and (thread_id is None or view.get("thread_id") == thread_id)
        for view in _views.get(uid, {}).values()
    )


def notify(users):
    if _loop is None or _loop.is_closed():
        return
    def wake():
        for uid in users:
            if uid in _subscribers:
                _wakes[uid] = next(_wake_gen)
            for signal in _subscribers.get(uid, {}).values():
                signal.set()
    _loop.call_soon_threadsafe(wake)


async def _events_after(uid, cursor):
    if uid not in _wakes:
        _wakes[uid] = next(_wake_gen)
    key = (uid, cursor, _wakes[uid])
    task = _reads.get(key)
    if task is None:
        task = asyncio.ensure_future(asyncio.to_thread(chat_store.events_after, uid, cursor, limit=EVENT_BATCH))
        _reads[key] = task
        task.add_done_callback(lambda done: _reads.pop(key) if _reads.get(key) is done else None)
    return await asyncio.shield(task)


def start():
    global _loop, _closing
    _loop = asyncio.get_running_loop()
    _closing = False


async def stop():
    global _closing
    _closing = True
    sockets = [ws for subscribers in _subscribers.values() for ws in subscribers]
    await asyncio.gather(*(ws.close(code=1012) for ws in sockets), return_exceptions=True)


async def reauth_user(uid):
    """Drop every socket for uid with a retryable code: each reconnects with
    its current cookie, and a cookie a password change revoked gets 4401."""
    sockets = list(_subscribers.get(uid, {}))
    await asyncio.gather(*(ws.close(code=1012) for ws in sockets), return_exceptions=True)


async def close_session(uid, csrf):
    sockets = [ws for ws in _subscribers.get(uid, {}) if ws.session.get("csrf") == csrf]
    await asyncio.gather(*(ws.close(code=4401) for ws in sockets), return_exceptions=True)


def _origin(origin):
    try:
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password or parsed.path not in ("", "/"):
            return None
        return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None


def replay_valid(uid, cursor):
    # A high-water mark alone cannot validate replay: the retention floor
    # remains authoritative after pruning. Read both off the event loop.
    # The cached committed cursor never runs ahead of the table, and a cached
    # floor is dropped before any prune starts (chat_tx.prune_events), so
    # either answers exactly; anything else falls back to the row.
    high = chat_store.committed_cursor(uid)
    floor = chat_store.committed_floor(uid)
    if high is None or floor is None or cursor > high:
        epoch = chat_store.prune_epoch()
        row = db.fetchone("SELECT cursor,floor FROM chat_event_cursors WHERE user_id=?", (uid,))
        high = int(row["cursor"]) if row else 0
        floor = int(row["floor"]) if row else 0
        if row:
            chat_store.remember_floor(uid, floor, epoch)
    return floor <= cursor <= high


def view_replay(uid, thread, since, through):
    """The run.progress of `thread` in (since, through], whole. This socket
    sent them as run.ticks while the page showed another thread, and the
    snapshot the page opened is durable only up to `since`. None when the
    retention floor or VIEW_REPLAY_MAX leaves a gap: the page then reopens
    the socket at its snapshot, as before."""
    rows, at = [], since
    for _ in range(VIEW_REPLAY_MAX // 256):
        batch = [row for row in chat_store.events_after(uid, at, limit=256) if row["id"] <= through]
        rows += [row for row in batch if row["type"] == "run.progress" and row["thread_id"] == thread]
        if len(batch) < 256:
            # After the read, as the stream checks: a prune meanwhile moved the floor.
            return rows if replay_valid(uid, since) else None
        at = batch[-1]["id"]
    return None


# JavaScript trim() and /\s+/ in the two notification paths.
_ALERT_SPACE = (" \t\n\r\v\f\xa0\u1680\u2000\u2001\u2002\u2003\u2004"
                "\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000\ufeff")
_ALERT_CHAR = re.compile(f"[{_ALERT_SPACE}]+|.")


def _alert_text(message):
    # The last nonblank content block wins over the joined turn. Keep 160
    # characters verbatim for the OS alert. The card collapses whitespace
    # before cutting to 140, so also keep up to 141 collapsed characters
    # past that prefix (one extra lets the card decide on its ellipsis).
    text = ""
    segments = message.get("segments")
    for part in reversed(segments) if isinstance(segments, list) else ():
        if isinstance(part, dict) and part.get("type") == "content":
            text = str(part.get("text") or "").strip(_ALERT_SPACE)
            if text:
                break
    if not text:
        text = str(message.get("content") or "").strip(_ALERT_SPACE)
    tail = itertools.islice(_ALERT_CHAR.finditer(text, 160), 141)
    return text[:160] + "".join(text[m.start()] for m in tail)


def _for_socket(row, viewed, thread, compact_ends):
    """Compact progress and opted-in completions without changing shared rows.

    The full patch stream of every subagent would force the client to replay
    patches it mostly discards; the viewed agent streams in full while the
    rest surface as a tick (enough for list rows and tool chips). Pending
    permission asks always pass through — the dock queue is fed from them.

    run.progress of a thread other than the one the socket views becomes a
    run.tick: the page applies only the open thread's patches and reads a
    thread it opens from its snapshot. thread None (a page that names no
    thread) keeps them all.
    """
    payload = row["payload"]
    if thread is not None and row["thread_id"] != thread and isinstance(payload, dict):
        if row["type"] == "run.progress":
            return {"id": row["id"], "type": "run.tick", "thread_id": row["thread_id"], "payload": {"run_id": payload.get("run_id")}}
        if compact_ends and row["thread_id"] and isinstance(payload.get("message"), dict):
            root = row["type"] in ("run.completed", "run.failed", "run.interrupted", "run.cancelled")
            child = row["type"] == "agent.completed" and payload.get("run_id") != viewed
            # A failed transcript merge (null revision) may leave this event
            # the only copy of the reply the client can recover.
            if child or (root and payload.get("revision") is not None):
                light = payload.copy()
                message = light.pop("message")
                light["end_preview"] = {"error": message.get("error") or ""}
                if row["type"] in ("run.completed", "run.failed"):
                    light["end_preview"]["content"] = _alert_text(message)
                return {**row, "payload": light}
    if row["type"] != "agent.progress" or not isinstance(payload, dict):
        return row
    run_id = payload.get("run_id")
    if not isinstance(run_id, str) or run_id == viewed:
        return row
    tick = {"run_id": run_id}
    if "current" in payload:
        tick["current"] = payload["current"]
    if row["thread_id"] == thread and "last_call" in payload:
        tick["last_call"] = payload["last_call"]
    events = payload.get("events") if isinstance(payload.get("events"), list) else []
    patch = events[0].get("fuse") if events and isinstance(events[0], dict) else None
    if isinstance(patch, dict) and patch.get("event") == "message.patch":
        content = patch.get("content")
        if isinstance(content, dict):
            tick["len"] = int(content.get("from") or 0) + len(content.get("text") or "")
        if type(patch.get("streamOut")) is int:
            tick["streamOut"] = patch["streamOut"]
        if patch.get("elapsedMs") is not None:
            tick["elapsedMs"] = patch["elapsedMs"]
    tools = payload.get("tools")
    if isinstance(tools, list):
        tick["tools"] = len(tools)
        for trace in reversed(tools) if "current" not in tick else []:
            if isinstance(trace, dict) and trace.get("status") in ("running", "progress", "queued"):
                tick["current"] = str(trace.get("name") or "")
                break
    if payload.get("parent_run_id"):
        tick["parent_run_id"] = payload["parent_run_id"]
        tick["root_run_id"] = payload.get("root_run_id")
    permissions = payload.get("permissions")
    if isinstance(permissions, list):
        # Resolution is as important as the ask: filtering to pending leaves
        # stale cards visible when an unviewed child receives a decision.
        tick["permissions"] = permissions
    return {"id": row["id"], "type": "agent.tick", "thread_id": row["thread_id"], "payload": tick}


@router.websocket("/chat/events")
async def events(ws: WebSocket):
    expected = ("https" if ws.url.scheme == "wss" else "http") + "://" + ws.url.netloc
    uid = ws.session.get("uid")
    if _origin(ws.headers.get("origin", "")) != _origin(expected):
        logger.warning("chat/events rejected origin=%r expected=%r scheme=%r", ws.headers.get("origin", ""), expected, ws.url.scheme)
        await ws.close(code=4403)
        return
    if not uid or not await asyncio.to_thread(accounts.session_user, ws.session):
        logger.warning("chat/events rejected auth uid=%r", uid)
        await ws.close(code=4401)
        return
    if _closing:
        await ws.close(code=1012)
        return
    try:
        cursor = int(ws.query_params.get("cursor", "0"))
        if cursor < 0 or cursor > 2**53 - 1:
            raise ValueError
    except ValueError:
        logger.warning("chat/events rejected cursor=%r", ws.query_params.get("cursor"))
        await ws.close(code=4400)
        return
    await ws.accept()
    signal = asyncio.Event()
    # Newest tab wins: retire the oldest socket instead of rejecting. No await
    # up to the insert, so a burst of opens cannot pass the cap.
    live, retired = _subscribers[uid], []
    while len(live) >= MAX_CONNECTIONS_PER_USER:
        oldest = next(iter(live))
        live.pop(oldest).set()
        retired.append(oldest)
    live[ws] = signal
    started = last_pong = time.monotonic()
    view = {"run_id": None, "thread_id": ws.query_params.get("thread"), "active": False, "seen": started}
    _views[uid][ws] = view
    compact_ends = ws.query_params.get("compact_ends") == "1"

    async def send(data):
        async with asyncio.timeout(5):
            await ws.send_json(data)

    async def receive():
        nonlocal last_pong
        while True:
            message = await ws.receive_text()
            if message == "pong":
                last_pong = view["seen"] = time.monotonic()
                continue
            # The client names the subagent whose full patch stream it renders
            # and the thread it shows; every other live subagent arrives as a
            # compact agent.tick, every other thread's run as a run.tick.
            try:
                import json as _json

                data = _json.loads(message)
            except (ValueError, TypeError):
                await ws.close(code=4400)
                return
            if not isinstance(data, dict) or data.get("type") != "view":
                await ws.close(code=4400)
                return
            if "active" in data:
                view["active"] = data.get("active") is True
                view["seen"] = time.monotonic()
            if "run_id" in data:
                run_id = data.get("run_id")
                view["run_id"] = run_id if isinstance(run_id, str) and run_id else None
            if "thread_id" in data:
                thread_id = data.get("thread_id")
                view["thread_id"] = thread_id if isinstance(thread_id, str) else ""
                # A thread opened mid-reply names the cursor its snapshot is
                # durable to: what went out as run.ticks since comes again
                # whole, in a "view" answer, instead of a socket reopen.
                since = data.get("cursor")
                valid = view["thread_id"] and type(since) is int and 0 < since <= 2**53 - 1
                view["replay"] = (view["thread_id"], since) if valid else None
                if valid:
                    signal.set()

    reader = asyncio.create_task(receive())
    reader.add_done_callback(lambda _: signal.set())
    try:
        await asyncio.gather(*(old.close(code=1012) for old in retired), return_exceptions=True)
        if not await asyncio.to_thread(replay_valid, uid, cursor):
            await send({"type": "resync_required"})
            return
        ready = False
        last_ping = time.monotonic()
        while not _closing and not reader.done():
            signal.clear()
            # Read together, with no await between: every row sent as a tick
            # for the open thread is before the cursor its replay starts at.
            replay, thread = view.pop("replay", None), view["thread_id"]
            if replay is not None:
                events = await asyncio.to_thread(view_replay, uid, replay[0], replay[1], cursor) if replay[1] < cursor else []
                await send({"type": "view", "thread_id": replay[0], "events": events})
            rows = await _events_after(uid, cursor)
            # Validate after the read: a prune committed between a check and
            # the read deletes events past the cursor and moves the floor, so
            # only a floor read after the batch proves the batch is gap-free.
            if not await asyncio.to_thread(replay_valid, uid, cursor):
                await send({"type": "resync_required"})
                return
            # Before the batch: a stream that never runs dry still re-checks
            # the session and hits the 30-minute cap.
            now = time.monotonic()
            if now - last_ping >= 15:
                owner = await asyncio.to_thread(accounts.session_user, ws.session)
                if now - started > 1800 or now - last_pong > 60 or not owner:
                    await ws.close(code=4401 if not owner else 1012)
                    return
                await send({"type": "ping"})
                last_ping = now
            if rows:
                rows = [_for_socket(row, view["run_id"], thread, compact_ends) for row in rows]
                await send({"type": "events", "events": rows})
                cursor = rows[-1]["id"]
                # A short read exhausted its snapshot. Only wait at a known
                # commit, and never clear a wake or view change during send.
                if len(rows) == EVENT_BATCH or signal.is_set() or chat_store.committed_cursor(uid) != cursor:
                    continue
                del rows  # Do not hold a large reply through the idle wait.
            if not ready:
                # A deploy restarts Fuse and drops every socket, so the build
                # on the reconnect's ready tells an open page it is stale.
                # view_replay: this server answers a view that names a cursor.
                await send({"type": "ready", "cursor": cursor, "build": static_assets.build_id(), "view_replay": True})
                ready = True
            # Local commits wake immediately. Timeout also checks disconnects/auth.
            try:
                await asyncio.wait_for(signal.wait(), timeout=15)
            except TimeoutError:
                pass
    except (WebSocketDisconnect, RuntimeError, TimeoutError, OSError):
        pass
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        _subscribers[uid].pop(ws, None)
        _views[uid].pop(ws, None)
        if not _views[uid]:
            _views.pop(uid, None)
        if not _subscribers[uid]:
            _subscribers.pop(uid, None)
            _wakes.pop(uid, None)
        try:
            await ws.close()
        except (RuntimeError, WebSocketDisconnect, OSError):
            pass
