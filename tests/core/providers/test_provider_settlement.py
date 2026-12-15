"""Failed 200s are billed once, including the last usage the adapter saw."""
import asyncio
import inspect
from types import SimpleNamespace

import httpx
import pytest

from app import api, chat_runs
from app.chat_generation.consume import consume_round
from app.proxy import UsageStream
from app.sources.base import ChatResult
from tests.core.helpers import quick_user

from ._support import completion, drain, events, key, route, source, sse


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("failure", ["error", "network_error", "body_error"])
def test_failed_200_is_not_a_success_or_replayed_on_another_key(fresh_db, upstream, stream, failure):
    uid = quick_user()
    sid = source("openai", {"base_url": "https://up.test"})
    key(sid, "first")
    key(sid, "second")
    route("m", sid)
    obj = completion("part")
    if failure == "body_error":
        obj["error"] = {"message": "failed after output"}
    else:
        obj["choices"][0]["finish_reason"] = failure
    reply = httpx.Response(200, content=sse(obj)) if stream else httpx.Response(200, json=obj)
    upstream.on("POST", "/chat/completions", reply)

    async def go():
        response = await api.dispatch_chat(chat_runs.internal_request(uid), {"id": uid}, {
            "model": "m", "stream": stream, "messages": [{"role": "user", "content": "hi"}],
        })
        if stream:
            await drain(response.body_iterator)
        else:
            assert response.status_code == 502

    asyncio.run(go())
    assert len(upstream.requests) == 1
    (row,) = events()
    assert (row["request_status"], row["total_tokens"]) == ("failed", 12)


def test_error_settles_after_tail_and_adapter_finally(fresh_db):
    uid = quick_user()
    src = SimpleNamespace(source_id=source("openai"), type_id="openai")
    collected = {}

    async def stream():
        try:
            yield sse({"error": {"message": "overloaded"}}, done=False)
            yield sse({"usage": {"completion_tokens": 2}, "choices": []})
        finally:
            collected.update(prompt_tokens=11, stream_status="failed", usage_status="partial")

    async def go():
        result = ChatResult(status=200, stream=UsageStream(stream(), collected))
        return [item async for item in consume_round(result, {"id": uid}, src, "m", "m")]

    [(kind, summary)] = asyncio.run(go())
    assert kind == "done" and summary["error"] and summary["usage"]["prompt_tokens"] == 11
    assert (summary["usage"]["completion_tokens"], summary["usage"]["usage_status"]) == (2, "partial")
    (row,) = events()
    assert (row["request_status"], row["prompt_tokens"], row["completion_tokens"]) == ("failed", 11, 2)
    assert row["usage_status"] == "partial"


def test_unstarted_tap_and_source_release_once_on_python_311(fresh_db, monkeypatch):
    monkeypatch.delattr(inspect, "getasyncgenstate", raising=False)
    uid = quick_user()
    sid = source("openai")
    closed = []

    async def stream():
        pytest.fail("unstarted stream was read")
        yield b""

    async def cleanup():
        closed.append("response")

    async def go():
        inner = UsageStream(stream(), {}, cleanup=(cleanup,), on_close=lambda: closed.append("pool"))
        args = (uid, sid, None, "m")
        response = api._TapResponse(api._tap(inner, *args), lambda: api._settle_tap(inner, {}, "cancelled", *args))
        await response.body_iterator.aclose()
        await response.body_iterator.aclose()

    asyncio.run(go())
    assert closed == ["response", "pool"]
    assert [row["request_status"] for row in events()] == ["cancelled"]
