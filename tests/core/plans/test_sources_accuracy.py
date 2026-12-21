"""Only provider evidence can identify a plan's meter and completed usage."""
import asyncio
import json

import httpx
import pytest

from app import db, pricing
from app.plan_usage import cycles, windows
from app.sources import antigravity_catalog, antigravity_stream, claude_stream, grok, lyber, pool_pick, zai
from tests.core.usage._support import user


def test_grok_paid_spend_still_guards_the_pool_but_is_not_plan_quota():
    cfg = {"currentPeriod": {"type": "MONTH"}, "onDemandUsed": {"val": 60}, "onDemandCap": {"val": 80}}
    billing = grok.parse_billing_payload(cfg)
    assert windows.normalize(billing) == []
    assert pool_pick.grok_usage_percent({}, {"billing": billing}) == 75
    assert grok.apply_usage_guard({}, {}, billing)[2] == 75
    with_plan = grok.parse_billing_payload({**cfg, "creditUsagePercent": 0})
    assert windows.normalize(with_plan)[0]["pct"] == 0
    assert pool_pick.grok_usage_percent({}, {"billing": with_plan}) == 0


def test_zai_unknown_limits_never_inherit_durations_from_reset_order():
    limits = [{"type": "CREDIT_LIMIT", "unit": 3, "number": 5.5, "percentage": 80},
              {"type": "TOKENS_LIMIT", "percentage": 98, "nextResetTime": 1_900_000_000_000}]
    parsed = zai.parse_quota_payload({"limits": limits})
    assert zai.billing_has_subscription(parsed) and windows.normalize(parsed) == []
    limits.append({"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "percentage": 15})
    parsed = zai.parse_quota_payload({"limits": limits})
    assert [(w["k"], w["pct"]) for w in windows.normalize(parsed)] == [("7d", 15)]
    assert pool_pick.zai_usage_percent({"billing": parsed}) == 98


def test_lyber_balance_includes_prepaid_so_it_cannot_measure_plan_capacity(monkeypatch):
    async def get(client, url, **kwargs):
        data = {"credits": {"available_micro_usdc": 90}, "limits": {"account": {"committed_micro": 10},
                "month_start": "2027-02-01T00:00:00Z"}, "serving-limits": {"requests_per_minute": 300}}
        return httpx.Response(200, json=data[url.rsplit("/", 1)[-1]])

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    usage, err = asyncio.run(lyber.read_usage("test"))
    assert not err and usage["plan_type"] == "pro"
    (meter,) = windows.normalize(usage)
    assert (meter["pct"], meter["span"]) == (10, 28 * 86400)
    assert not cycles._belongs("lyber", cycles._meter("lyber", meter["k"]), "model")


def _sse(*frames):
    return httpx.Response(200, content="".join(f"data: {json.dumps(frame)}\n\n" for frame in frames).encode())


@pytest.mark.parametrize("meta,status", [
    ({"promptTokenCount": 50, "candidatesTokenCount": 4}, "complete"),
    ({"promptTokenCount": 50}, "partial"),
    ({"promptTokenCount": 50, "candidatesTokenCount": 4, "totalTokenCount": 55}, "partial"),
    ({"promptTokenCount": True, "candidatesTokenCount": 4}, "partial"),
    ({}, "unknown"),
])
def test_antigravity_nonstream_counts_do_not_depend_on_nested_cache_or_reasoning_fields(meta, status):
    frame = {"response": {"usageMetadata": meta, "candidates": [{"finishReason": "STOP"}]}}
    code, _, usage = asyncio.run(antigravity_stream._aggregate(_sse(frame), "gemini-4-neon", {}))
    assert code == 200 and usage["usage_status"] == status


def test_antigravity_early_snapshot_is_not_complete_when_final_counts_are_absent():
    frames = [{"usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 1}},
              {"candidates": [{"finishReason": "STOP"}]}]
    collected = {}

    async def drain():
        async for _ in antigravity_stream._translated_stream(_sse(*frames), "gemini-4-neon", collected, {}):
            pass

    asyncio.run(drain())
    assert (collected["stream_status"], collected["usage_status"]) == ("complete", "partial")


def test_claude_starting_output_is_not_the_final_count_or_proof_of_zero_writes():
    start = {"type": "message_start", "message": {"usage": {"input_tokens": 15, "output_tokens": 1}}}
    body = asyncio.run(claude_stream._aggregate(_sse(start, {"type": "message_stop"}), "claude-sonnet-5"))
    assert body["usage"]["usage_status"] == "partial"
    assert body["usage"]["cache_usage_status"] == "unknown"


def test_claude_missing_cache_write_count_is_not_a_reported_zero():
    frame = {"type": "message_start", "message": {"usage": {"input_tokens": 1, "cache_read_input_tokens": 15}}}
    delta = {"type": "message_delta", "usage": {"output_tokens": 5}}
    body = asyncio.run(claude_stream._aggregate(_sse(frame, delta, {"type": "message_stop"}), "claude-sonnet-5"))
    assert body["usage"]["cache_usage_status"] == body["usage"]["usage_status"] == "partial"


def test_claude_explicit_cache_ttl_and_served_model_survive_repricing(fresh_db):
    uid, served = user(), "claude-sonnet-5"
    for short in (0, 100, 40):
        creation = {"ephemeral_5m_input_tokens": short, "ephemeral_1h_input_tokens": 100 - short}
        start = {"type": "message_start", "message": {"model": served, "usage": {
            "input_tokens": 10, "cache_read_input_tokens": 0, "cache_creation": creation}}}
        delta = {"type": "message_delta", "usage": {"output_tokens": 5}}
        reply = {}
        body = asyncio.run(claude_stream._aggregate(_sse(start, delta, {"type": "message_stop"}), "alias", reply))
        assert "served_model" not in body["usage"]
        db.record_usage(uid, None, None, "alias", reply["usage"], provider="claude")
    db.save_model_price("claude", served, 4_000_000, 0, 10_000_000, None, origin="default", cache_write_rate=8_000_000)
    rows = db.fetchall("SELECT model, requested_model, cache_write_tokens, pricing_known, estimated_cost_micros "
                       "FROM usage_events ORDER BY id")
    assert all((r["model"], r["requested_model"], r["cache_write_tokens"]) == (served, "alias", 100) for r in rows)
    assert [(r["pricing_known"], r["estimated_cost_micros"]) for r in rows] == [(1, 890), (1, 590), (0, 0)]


def test_antigravity_catalog_uses_the_same_slug_as_served_usage(monkeypatch):
    monkeypatch.setattr(antigravity_catalog, "_models_cache", (0, ["antigravity/gemini-4-neon"]))
    frame = {"modelVersion": "gemini-4-neon", "candidates": [{"finishReason": "STOP"}],
             "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 4}}
    _, body, usage = asyncio.run(antigravity_stream._aggregate(_sse(frame), "alias", {}))
    assert "served_model" not in body["usage"]
    assert ("antigravity", usage["served_model"]) in pricing._listed_pool_models()


def test_claude_pool_does_not_inherit_an_api_keys_five_minute_write(fresh_db, monkeypatch):
    model = "claude-extra"
    monkeypatch.setattr(pricing, "_listed_pool_models", lambda: {("claude", model)})
    db.save_model_price("anthropic", model, 4_000_000, 0, 10_000_000, None, cache_write_rate=5_000_000)
    pricing.auto_price()
    row = db.fetchone("SELECT cache_write_micros_per_million FROM model_prices WHERE provider='claude' AND model=?", (model,))
    assert row["cache_write_micros_per_million"] == 8_000_000
