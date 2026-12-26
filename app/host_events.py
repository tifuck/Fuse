"""Session WebSocket for the Projects page. Snapshot plus live host/pending updates."""
from __future__ import annotations

import asyncio
import time
from collections import defaultdict
from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from . import accounts, agent_hub, hosts

router = APIRouter()
_subscribers: dict[int, dict] = defaultdict(dict)
_event_sockets: dict[int, int] = defaultdict(int)
_stat_sockets: dict[int, int] = defaultdict(int)
_stat_open: dict[int, set] = defaultdict(set)
_loop = None
_closing = False
MAX_CONNECTIONS_PER_USER = 8


def publish(user_id, msg):
    if _loop is None or _loop.is_closed() or user_id is None:
        return
    uid = int(user_id)
    payload = msg if isinstance(msg, dict) else {"type": "noop"}

    def wake():
        for queue in list(_subscribers.get(uid, {}).values()):
            while True:
                try:
                    queue.put_nowait(payload)
                    break
                except asyncio.QueueFull:
                    # Drop the oldest state update, keep the newest.
                    try:
                        queue.get_nowait()
                    except Exception:
                        break

    try:
        _loop.call_soon_threadsafe(wake)
    except RuntimeError:
        pass


def start():
    global _loop, _closing
    _loop = asyncio.get_running_loop()
    _closing = False


async def stop():
    global _closing
    _closing = True
    sockets = [ws for subs in _subscribers.values() for ws in subs]
    await asyncio.gather(*(ws.close(code=1012) for ws in sockets), return_exceptions=True)


def _user_sockets(uid) -> list:
    return [*_subscribers.get(uid, ()), *_stat_open.get(uid, ())]


async def close_user(uid, code=4401):
    sockets = _user_sockets(uid)
    await asyncio.gather(*(ws.close(code=code) for ws in sockets), return_exceptions=True)


async def close_session(uid, sid):
    """Logout: only the signed-out session's sockets; other sessions stay open."""
    sockets = [ws for ws in _user_sockets(uid) if ws.session.get("sid") == sid]
    await asyncio.gather(*(ws.close(code=4401) for ws in sockets), return_exceptions=True)


def _reserve(counts: dict[int, int], uid, cap: int = MAX_CONNECTIONS_PER_USER) -> bool:
    """Take one of uid's socket slots. Called before any await, so concurrent
    opens cannot all pass the cap; every True needs one _release."""
    if _closing or counts.get(uid, 0) >= cap:
        return False
    counts[uid] += 1
    return True


def _release(counts: dict[int, int], uid) -> None:
    counts[uid] -= 1
    if counts[uid] <= 0:
        counts.pop(uid, None)


def _origin(origin):
    try:
        parsed = urlsplit(origin)
        if parsed.scheme not in ("http", "https") or parsed.username or parsed.password or parsed.path not in ("", "/"):
            return None
        return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None


@router.websocket("/hosts/events")
async def events(ws: WebSocket):
    expected = ("https" if ws.url.scheme == "wss" else "http") + "://" + ws.url.netloc
    uid = ws.session.get("uid")
    if _origin(ws.headers.get("origin", "")) != _origin(expected):
        await ws.close(code=4403)
        return
    if not await asyncio.to_thread(accounts.session_user, ws.session):
        await ws.close(code=4401)
        return
    if not _reserve(_event_sockets, uid):
        await ws.close(code=4429)
        return
    try:
        await ws.accept()
    except BaseException:
        _release(_event_sockets, uid)
        raise
    queue: asyncio.Queue = asyncio.Queue(maxsize=64)
    _subscribers[uid][ws] = queue
    last_pong = time.monotonic()

    async def send(data):
        async with asyncio.timeout(5):
            await ws.send_json(data)

    async def receive():
        nonlocal last_pong
        while True:
            message = await ws.receive_text()
            if message != "pong":
                await ws.close(code=4400)
                return
            last_pong = time.monotonic()

    reader = asyncio.create_task(receive())
    try:
        bundle = await asyncio.to_thread(hosts.list_bundle, uid)
        await send(
            {
                "type": "ready",
                "hosts": bundle.get("hosts") or [],
                "pending": bundle.get("pending") or [],
                "vault": bundle.get("vault") or "locked",
                "base": bundle.get("base") or "",
            }
        )
        last_ping = time.monotonic()
        started = time.monotonic()
        while not _closing and not reader.done():
            now = time.monotonic()
            if now - last_ping >= 15:
                owner = await asyncio.to_thread(accounts.session_user, ws.session)
                if now - started > 1800 or now - last_pong > 60 or not owner:
                    await ws.close(code=4401 if not owner else 1012)
                    return
                await send({"type": "ping"})
                last_ping = now
            try:
                msg = await asyncio.wait_for(queue.get(), timeout=15)
            except TimeoutError:
                continue
            await send(msg)
    except (WebSocketDisconnect, RuntimeError, TimeoutError, OSError):
        pass
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        _subscribers[uid].pop(ws, None)
        if not _subscribers[uid]:
            _subscribers.pop(uid, None)
        _release(_event_sockets, uid)
        try:
            await ws.close()
        except (RuntimeError, WebSocketDisconnect, OSError):
            pass


@router.websocket("/hosts/{host_id}/stats")
async def stats(ws: WebSocket, host_id: int):
    """A connector machine's live usage for the chat's stats card. Samples
    flow only while a socket is open; the page closes it when hidden."""
    expected = ("https" if ws.url.scheme == "wss" else "http") + "://" + ws.url.netloc
    uid = ws.session.get("uid")
    if _origin(ws.headers.get("origin", "")) != _origin(expected):
        await ws.close(code=4403)
        return
    if not uid or not await asyncio.to_thread(accounts.session_user, ws.session):
        await ws.close(code=4401)
        return
    host = await asyncio.to_thread(hosts.host_access, uid, host_id)
    if not host or host["auth_type"] != "agent" or host["disabled"]:
        await ws.close(code=4404)
        return
    if not _reserve(_stat_sockets, uid):
        await ws.close(code=4429)
        return
    try:
        await ws.accept()
    except BaseException:
        _release(_stat_sockets, uid)
        raise
    _stat_open[uid].add(ws)

    async def receive():
        while True:
            await ws.receive_text()  # nothing is expected; this notices the close

    reader = asyncio.create_task(receive())
    try:
        async with agent_hub.watch_stats(uid, host_id) as samples:
            started = checked = time.monotonic()
            while not _closing and not reader.done():
                getter = asyncio.ensure_future(samples.get())
                done, _ = await asyncio.wait({getter, reader}, timeout=15, return_when=asyncio.FIRST_COMPLETED)
                if getter in done:
                    async with asyncio.timeout(5):
                        await ws.send_json({"type": "stats", **getter.result()})
                else:
                    getter.cancel()
                now = time.monotonic()
                if now - checked >= 15:
                    checked = now
                    if now - started > 1800 or not await asyncio.to_thread(accounts.session_user, ws.session):
                        await ws.close(code=1012)
                        return
    except (WebSocketDisconnect, RuntimeError, TimeoutError, OSError):
        pass
    finally:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        _stat_open[uid].discard(ws)
        if not _stat_open[uid]:
            _stat_open.pop(uid, None)
        _release(_stat_sockets, uid)
        try:
            await ws.close()
        except (RuntimeError, WebSocketDisconnect, OSError):
            pass
