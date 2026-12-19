"""Stream and non-stream usage settles at the provider's final counts."""
import asyncio

import httpx
import pytest

from app import api, db, proxy
from app.sources import claude_stream
from tests.core.helpers import quick_user
from ._support import drain, events, source, sse, sse_response


@pytest.mark.parametrize("reverse", [False, True])
def test_split_usage_with_a_cumulative_total_bills_only_generated_output(fresh_db, upstream, reverse):
    uid, sid = quick_user(), source("openrouter")
    db.save_model_price("openrouter", "a/m", 1_000_000, None, 2_000_000, None)
    frames = [{"usage": {"prompt_tokens": 100}}, {"usage": {"completion_tokens": 7, "total_tokens": 107}}]
    if reverse:
        frames.reverse()
    upstream.on("POST", "/chat/completions", sse_response(*frames))

    async def go():
        async with httpx.AsyncClient() as client:
            _, _, stream, usage, _ = await proxy.openai_chat(client, "https://up.test/chat/completions", {},
                                                             {"model": "a/m", "stream": True, "messages": []})
            await drain(api._tap(stream, uid, sid, None, "a/m", provider="openrouter"))
            assert (usage["output_tokens"], usage["total_tokens"]) == (7, 107)

    asyncio.run(go())
    (row,) = events()
    assert (row["output_tokens"], row["total_tokens"], row["estimated_cost_micros"]) == (7, 107, 114)


@pytest.mark.parametrize("final", [3000, 0])
def test_last_explicit_charge_wins_even_after_an_unpriced_frame(fresh_db, final):
    uid, sid = quick_user(), source("openrouter")

    async def stream():
        yield sse({"usage": {"prompt_tokens": 20, "cost_micros": 1000}},
                  {"usage": {"completion_tokens": 4, "cost_micros": final}},
                  {"usage": {"prompt_tokens": 20, "completion_tokens": 4}})

    asyncio.run(drain(api._tap(stream(), uid, sid, None, "a/m", provider="openrouter")))
    db.save_model_price("openrouter", "a/m", 1_000_000, None, 2_000_000, None)
    assert events()[0]["reported_cost_micros"] == final
    assert db.fetchone("SELECT cost FROM usage_rollup_hourly")["cost"] == final


def test_nonstream_claude_records_complete_counts_only_on_success(fresh_db):
    uid, sid = quick_user(), source("claude")
    frames = [{"type": "message_start", "message": {"usage": {"input_tokens": 100}}},
              {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 7}},
              {"type": "message_stop"}]
    for data in (frames, frames[:-1], frames[-1:]):
        response = httpx.Response(200, content=sse(*data, done=False))
        body = asyncio.run(claude_stream._aggregate(response, "claude-sonnet-5"))
        db.record_usage(uid, sid, None, "claude-sonnet-5", body.get("_fuse_usage") or body.get("usage") or {},
                        request_status="failed" if body.get("error") else "success")
    assert [row["usage_status"] for row in events()] == ["complete", "partial", "unknown"]
