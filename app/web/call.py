"""/chat/call: the voice call socket (app/call_session.py).

It authenticates like the terminal's (app/web/terminal.py): exact Origin, the
session cookie, checked again every 15 s. JSON messages carry control and
captions, binary ones audio: 16 kHz mono PCM16 in, one encoded phrase out right
behind its {"type": "audio"}. The first message is {"type": "start"}; its
call_id lets a dropped connection come back to its conversation."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from uuid import uuid4

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .. import accounts, call_session, chats
from ..host_events import _origin
from ..security import limiter
from .terminal import _close

logger = logging.getLogger(__name__)
router = APIRouter()

RECHECK_SECONDS = 15
SEND_TIMEOUT = 10
MAX_CALLS = 32  # on the whole server; an account has one
IDLE_SECONDS = 2 * 60 * 60
FRAME_BYTES = 16_384
# Audio may run this far ahead of the clock (a stalled network catching up).
AHEAD_SECONDS = 10
_live: dict[int, "Line"] = {}
_closing = False


class Line:
    """One account's open call."""

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.gone = asyncio.Event()
        self.code = 1000
        self.last: dict | None = None
        self._lock = asyncio.Lock()

    def end(self, code: int, last: dict | None = None) -> None:
        if not self.gone.is_set():
            self.code, self.last = code, last
            self.gone.set()

    async def send(self, message: dict, audio: bytes | None = None) -> None:
        if self.gone.is_set():
            return
        try:
            async with self._lock, asyncio.timeout(SEND_TIMEOUT):
                await self.ws.send_json(message)
                if audio is not None:
                    await self.ws.send_bytes(audio)
        except (RuntimeError, WebSocketDisconnect, OSError, TimeoutError):
            self.end(1011)


async def stop() -> None:
    global _closing
    _closing = True
    for line in list(_live.values()):
        line.end(1012)


async def close_user(uid: int, code: int = 4401) -> None:
    if code == 4401:
        call_session.forget_user(uid)
    if uid in _live:
        _live[uid].end(code)


async def sample(uid: int, name: str) -> None:
    """Let this account's call, if one is open, be heard in its new voice."""
    call = getattr(_live.get(uid), "call", None)
    if call is not None:
        await call.sample(name)


async def close_session(uid: int, sid) -> None:
    call_session.forget_user(uid)
    line = _live.get(uid)
    if line is not None and line.ws.session.get("sid") == sid:
        line.end(4401)


@router.websocket("/chat/call")
async def call_socket(ws: WebSocket):
    expected = ("https" if ws.url.scheme == "wss" else "http") + "://" + ws.url.netloc
    if _origin(ws.headers.get("origin", "")) != _origin(expected):
        await ws.close(code=4403)
        return
    user = await asyncio.to_thread(accounts.session_user, ws.session)
    if not user:
        await ws.close(code=4401)
        return
    if _closing:
        await ws.close(code=1012)
        return
    if not await asyncio.to_thread(call_session.available):
        await ws.close(code=4404)
        return
    uid = int(user["id"])
    await ws.accept()
    line = Line(ws)
    try:
        start = _start(await asyncio.wait_for(ws.receive_text(), RECHECK_SECONDS))
    except (ValueError, RecursionError, KeyError, asyncio.TimeoutError, WebSocketDisconnect, RuntimeError):
        await _close(ws, 4400)
        return
    if uid not in _live and len(_live) >= MAX_CALLS:
        await line.send({"type": "error", "text": "Every call line is busy. Try again in a few minutes."})
        await _close(ws, 4429)
        return
    call_id = start["call_id"]
    old = _live.get(uid)
    _live[uid] = line
    if old is not None:
        same = getattr(old, "call_id", None) == call_id
        old.end(4409, None if same else {"type": "error", "text": "This call moved to another window."})
        call_session.keep(uid, old.call_id, old.memory)
    memory = call_session.recall(uid, call_id) or call_session.Memory(
        start["thread_id"], {k: start[k] for k in ("kind", "host_id", "project_id")})
    if memory.thread_id is None:
        memory.thread_id = start["thread_id"]  # the page made its chat while the line was down
    line.call_id, line.memory = call_id, memory
    call = call_session.Call(dict(user), start, memory, line.send,
                             allow=lambda: limiter.allow(f"call:{uid}", 40, 60))
    line.call = call
    try:
        await _run(line, call)
    finally:
        if _live.get(uid) is line:
            del _live[uid]
            if not call.ended.is_set() and line.code not in (4400, 4401, 4404):
                call_session.keep(uid, call_id, memory)
        # The request's scope may be cancelled as soon as the peer leaves.
        with anyio.move_on_after(SEND_TIMEOUT, shield=True):
            await call.close()
            if line.last is not None:
                try:
                    await ws.send_json(line.last)
                except (RuntimeError, WebSocketDisconnect, OSError):
                    pass
            await _close(ws, line.code)


def _start(raw: str) -> dict:
    found = json.loads(raw)
    if not isinstance(found, dict) or found.get("type") != "start":
        raise ValueError("start expected")
    out = {k: found.get(k) for k in ("thread_id", "model", "tools", "context", "reasoning_effort",
                                     "kind", "host_id", "project_id", "memory_off", "call_id")}
    for key, limit in (("thread_id", 64), ("model", 200), ("call_id", 100), ("reasoning_effort", 40), ("kind", 20)):
        if out[key] is not None and not (isinstance(out[key], str) and len(out[key]) <= limit):
            raise ValueError(key)
    out["thread_id"] = out["thread_id"] or None
    out["call_id"] = out["call_id"] or str(uuid4())
    out["paused"] = found.get("paused") is True
    return out


async def _run(line: Line, call: call_session.Call) -> None:
    try:
        await call.open()
    except chats.ChatValidationError as exc:
        await line.send({"type": "error", "text": str(exc.detail)[:300]})
        line.end(4404)
        return
    except Exception:
        logger.exception("Call could not start")
        line.end(1011)
        return
    tasks = [asyncio.create_task(_reader(line, call)), asyncio.create_task(call.watch()),
             asyncio.create_task(call.ended.wait()), asyncio.create_task(line.gone.wait())]
    try:
        while True:
            done, _ = await asyncio.wait(tasks, timeout=RECHECK_SECONDS, return_when=asyncio.FIRST_COMPLETED)
            if done:
                if call.ended.is_set():
                    await line.send({"type": "ended"})
                break
            if not await asyncio.to_thread(accounts.session_user, line.ws.session):
                line.end(4401)
            elif time.monotonic() - call.last_voice > IDLE_SECONDS:
                call.ended.set()
    finally:
        for task in tasks:
            task.cancel()
        with anyio.move_on_after(SEND_TIMEOUT, shield=True):
            for result in await asyncio.gather(*tasks, return_exceptions=True):
                if isinstance(result, Exception):
                    logger.error("Call ended by an error", exc_info=result)
                    line.end(1011)


async def _reader(line: Line, call: call_session.Call) -> None:
    seen, credit = time.monotonic(), float(AHEAD_SECONDS)
    while True:
        try:
            message = await line.ws.receive()
        except RuntimeError:
            return line.end(1000)
        if message["type"] == "websocket.disconnect":
            return line.end(1000)
        data = message.get("bytes")
        if data is not None:
            now = time.monotonic()
            credit = min(AHEAD_SECONDS, credit + now - seen) - len(data) / (call_session.RATE * 2)
            seen = now
            if len(data) > FRAME_BYTES or credit < 0:
                return line.end(4400)
            await call.audio(data)
            continue
        try:
            control = json.loads(message.get("text") or "")
        except (ValueError, RecursionError):
            return line.end(4400)
        if isinstance(control, dict):
            await call.control(control)
