"""Stream and non-stream usage settles at the provider's final counts."""
import asyncio
import sys

import httpx
import pytest

from app import api, db, pricing, proxy
from app.sources import claude_stream
from scripts import backfill_usage_costs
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


def test_explicit_output_from_an_adapter_is_not_an_inferred_total():
    start = proxy.usage_from_obj({"usage": {"prompt_tokens": 100}})
    settled = proxy.merge_usage(start, {"output_tokens": 7, "usage_status": "partial"})
    assert (settled["output_tokens"], settled["total_tokens"]) == (7, 107)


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


def test_backfill_prices_historical_models_without_active_keys(fresh_db, upstream, monkeypatch):
    uid = quick_user()
    for provider in ("nanogpt", "lyber"):
        db.record_usage(uid, None, None, "a/m", {"prompt_tokens": 1000, "billing_lane": "subscription"},
                        at="2020-01-01T00:00:00Z", provider=provider)
    monkeypatch.setattr(pricing, "_listed_pool_models", set)
    monkeypatch.setattr(sys, "argv", ["backfill_usage_costs"])
    backfill_usage_costs.main()
    assert not upstream.requests
    upstream.on("GET", "openrouter.ai/api/v1/models", httpx.Response(200, json={"data": [{"id": "other/model"}]}))
    upstream.on("GET", "/subscription/v1/models", httpx.Response(200, json={"data": [{"id": "a/m"}]}))
    upstream.on("GET", "/v1/models", httpx.Response(200, json={"data": [
        {"id": "a/m", "pricing": {"prompt": 2, "completion": 6}}]}))
    upstream.on("GET", "/v1/catalog", httpx.Response(200, json={"data": [
        {"id": "a/m", "billing": {"input_micro_usdc_per_million_tokens": 4_000_000,
                                  "output_micro_usdc_per_million_tokens": 15_000_000}}]}))
    monkeypatch.setattr(sys, "argv", ["backfill_usage_costs", "--apply"])
    backfill_usage_costs.main()
    assert [row["estimated_cost_micros"] for row in events()] == [2000, 4000]


@pytest.mark.parametrize("cost", [10**400, {"total": 10**400}, {"usd": 10**400, "diem": 1}, float("inf"), float("nan")])
def test_a_cost_past_any_number_is_unknown_and_keeps_the_tokens(cost):
    usage = proxy.usage_from_obj({"usage": {"prompt_tokens": 5, "completion_tokens": 2, "cost": cost}})
    assert (usage["cost_micros"], usage["total_tokens"]) == (None, 7)
