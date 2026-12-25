"""Cursor RunSSE flow control over a scripted HTTP stream."""
import asyncio

import httpx
import pytest

from app.sources import cursor_agent as agent
from tests.core.helpers import wait_until_async
from tests.core.subscriptions.test_cursor import _frame, _text, _turn_end, _update, _wrap, routed


async def _start(monkeypatch, server, blobs=None):
    def handler(request):
        if request.url.path.endswith("/RunSSE"):
            return httpx.Response(200, content=server())
        return httpx.Response(200, json={})

    routed(monkeypatch, handler)
    run = agent.CursorRun(base="https://cursor.invalid", headers={}, timeout=httpx.Timeout(5),
                          blobs={} if blobs is None else blobs, tools=[])
    await run.start(b"request")
    return run


@pytest.mark.parametrize("limit,value", [("MAX_QUEUE_EVENTS", 1), ("MAX_QUEUE_BYTES", 3)])
def test_slow_consumer_stops_upstream_reads_and_drains_in_order(monkeypatch, limit, value):
    monkeypatch.setattr(agent, limit, value)
    sent = []

    async def server():
        for text in ("é", "ok", "!"):
            sent.append(text)
            yield _update(1, _text(1, text))
        yield _turn_end(output_tokens=3)

    async def go():
        run = await _start(monkeypatch, server)
        try:
            await wait_until_async(lambda: len(sent) >= 2)
            assert sent == ["é", "ok"]  # one queued, one blocked, no third read
            events = [e async for e in run.round()]
            assert events[:3] == [("text", "é"), ("text", "ok"), ("text", "!")]
            assert events[-1] == ("end", "stop")
        finally:
            await run.aclose()

    asyncio.run(asyncio.wait_for(go(), 5))


def test_terminal_error_cannot_be_lost_when_the_queue_is_full(monkeypatch):
    monkeypatch.setattr(agent, "MAX_QUEUE_EVENTS", 1)

    async def server():
        yield _update(1, _text(1, "first"))
        yield _frame(b'{"error":{"code":"resource_exhausted","message":"limit"}}', 2)

    async def go():
        run = await _start(monkeypatch, server)
        try:
            await wait_until_async(lambda: run.closed)
            events = run.round()
            assert await anext(events) == ("text", "first")
            with pytest.raises(agent.TurnError) as err:
                await anext(events)
            assert err.value.status == 429
        finally:
            await run.aclose()

    asyncio.run(asyncio.wait_for(go(), 5))


@pytest.mark.parametrize("blocked", ["reader", "consumer"])
def test_close_releases_blocked_reader_or_consumer(monkeypatch, blocked):
    monkeypatch.setattr(agent, "MAX_QUEUE_EVENTS", 1)
    ready = asyncio.Event()

    async def server():
        if blocked == "reader":
            yield _update(1, _text(1, "first"))
            ready.set()
            yield _update(1, _text(1, "second"))
        else:
            ready.set()
            await asyncio.Event().wait()

    async def go():
        run = await _start(monkeypatch, server)
        if blocked == "consumer":
            consumer = asyncio.create_task(anext(run.round()))
        await ready.wait()
        await run.aclose()
        assert all(task.done() for task in run._tasks)
        if blocked == "consumer":
            with pytest.raises(agent.TurnError, match="ended before"):
                await consumer

    asyncio.run(asyncio.wait_for(go(), 5))


def test_oversize_event_fails_instead_of_waiting_forever(monkeypatch):
    monkeypatch.setattr(agent, "MAX_QUEUE_BYTES", 3)

    async def server():
        yield _update(4, _text(1, "éé"))

    async def go():
        run = await _start(monkeypatch, server)
        try:
            with pytest.raises(agent.TurnError, match="queue byte limit"):
                await anext(run.round())
        finally:
            await run.aclose()

    asyncio.run(asyncio.wait_for(go(), 5))


def test_active_blob_limit_counts_history_keys_and_replacements_before_ack(monkeypatch):
    monkeypatch.setattr(agent, "MAX_BLOB_BYTES", 5)
    blobs = {b"a": b"old"}

    async def server():
        for key, data in ((b"a", b"x"), (b"b", b"yy"), (b"c", b"")):
            yield _frame(_wrap(4, _wrap(3, _wrap(1, key) + _wrap(2, data))))

    async def go():
        run = await _start(monkeypatch, server, blobs)
        try:
            with pytest.raises(agent.TurnError, match="blob limit"):
                await anext(run.round())
            assert blobs == {b"a": b"x", b"b": b"yy"}
            assert run._seq == 3  # start and two acks
        finally:
            await run.aclose()

    asyncio.run(asyncio.wait_for(go(), 5))
