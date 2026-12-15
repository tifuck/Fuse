"""Provider listing, endpoint review and Ollama delivery regressions."""
import asyncio

import httpx

from app import endpoints, sources
from app.providers import catalogs
from app.sources import pool_session

from ._support import key, source
from .test_endpoints import _settings, on, people
from .test_llama_ollama import _chat, _ndjson, olla


def test_listing_a_stale_catalog_observes_backoff_even_after_a_restart(fresh_db, upstream):
    sid = source("openai", {"base_url": "https://models.test"})
    key(sid, "test-key")
    catalogs.saved(sid, "openai", ["cached"], 60, now=0)
    upstream.on("GET", "/v1/models", httpx.Response(503), httpx.Response(200, json={"data": [{"id": "new"}]}))
    sources._seed_pool_catalogs()

    async def run():
        await sources.refresh_due_catalogs()
        for _ in range(2):
            assert await sources.models_union() == ["cached"]
            assert not sources._refreshing
            sources._model_cache.clear()
            sources._live.clear()
        assert len(upstream.requests) == 1
        catalogs.mark_due(sid)
        await sources.refresh_due_catalogs()
        assert await sources.models_union() == ["new"]

    asyncio.run(run())


def test_endpoint_recheck_does_not_certify_a_concurrent_edit(people, monkeypatch):
    owner, _, _ = people
    old, headers = _settings(headers=[{"name": "X-Key", "value": "old", "secret": True}])
    new, changed = _settings(url="https://new.example.com/v1", headers=[{"name": "X-Key", "value": "new", "secret": True}])
    sid = endpoints.create(owner, old, headers, [])
    current = [{"name": "Chat", "ok": True, "detail": "new host"}]

    async def check(cfg, secrets):
        assert (cfg, secrets) == (old, headers)
        endpoints.update(owner, sid, new, changed, current)
        return [{"name": "Chat", "ok": True, "detail": "old host"}]

    monkeypatch.setattr(endpoints, "run_checks", check)
    assert not endpoints.checks_pass(asyncio.run(endpoints.recheck(sid)))
    assert endpoints.admin_page()["rows"][0]["checks"] == current


def test_ollama_honors_completion_budget(olla, upstream):
    src, _ = olla
    upstream.on("POST", "/api/chat", httpx.Response(200, json={"message": {"content": "ok"}, "done": True}))
    _chat(src, {"max_completion_tokens": 17})
    assert upstream.sent("/api/chat")[0]["options"]["num_predict"] == 17


def test_closing_ollama_at_done_keeps_usage_and_pin(olla, upstream):
    src, cid = olla
    upstream.on("POST", "/api/chat", _ndjson({"done": True, "prompt_eval_count": 6, "eval_count": 3}))

    async def run():
        result = await src.chat({"model": "qwen3", "stream": True}, session_id="fx:done")
        async for chunk in result.stream:
            if chunk.strip() == b"data: [DONE]":
                break
        else:
            raise AssertionError("no [DONE]")
        await result.stream.aclose()
        return result.stream.usage

    usage = asyncio.run(run())
    assert (usage["stream_status"], usage["output_tokens"]) == ("complete", 3)
    assert pool_session.lookup(src.pin_kind, "fx:done") == cid
