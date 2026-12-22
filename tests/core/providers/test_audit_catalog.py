"""Stream handoff and model catalogs seen by each caller."""
import asyncio

import httpx
import pytest
from fastapi import HTTPException

from app import api, chat_runs, context_meter, model_caps, sources
from app.config import settings
from app.providers import model_prefs
from app.providers.access import Access
from app.sources import custom_endpoint, pool_policy
from app.web import models
from tests.core.helpers import quick_user

from ._support import completion, events, key, route, source


def test_cancellation_recording_attempts_closes_and_bills_the_unstarted_winner(fresh_db, upstream, monkeypatch):
    uid = quick_user()
    sid = source("ollama", {"base_url": "https://ollama.test/api"})
    key(sid, "first")
    key(sid, "second")
    route("qwen3", sid)

    async def unread():
        pytest.fail("the cancelled stream was read")
        yield b""

    winner = httpx.Response(200, content=unread())
    upstream.on("POST", "/api/chat", httpx.Response(429, json={"error": "too many requests"}), winner)
    record = api._record_attempts

    async def go():
        loop, task = asyncio.get_running_loop(), asyncio.current_task()

        def cancel(*args):
            record(*args)
            loop.call_soon_threadsafe(task.cancel)

        monkeypatch.setattr(api, "_record_attempts", cancel)
        body = {"model": "qwen3", "stream": True, "messages": [{"role": "user", "content": "hi"}]}
        with pytest.raises(asyncio.CancelledError):
            await api.dispatch_chat(chat_runs.internal_request(uid), {"id": uid}, body)
        assert winner.is_closed

    asyncio.run(go())
    assert [(r["request_status"], r["count_request"]) for r in events()] == [("failed", 0), ("cancelled", 1)]


def test_cancellation_recording_attempts_bills_a_finished_reply_once(fresh_db, upstream, monkeypatch):
    uid = quick_user()
    sid = source("ollama", {"base_url": "https://ollama.test/api"})
    key(sid, "first")
    key(sid, "second")
    route("qwen3", sid)
    upstream.on("POST", "/api/chat", httpx.Response(429, json={"error": "too many requests"}), httpx.Response(200, json={
        "message": {"role": "assistant", "content": "ok"}, "done": True, "prompt_eval_count": 10, "eval_count": 2}))
    record = api._record_attempts

    async def go():
        loop, task = asyncio.get_running_loop(), asyncio.current_task()

        def cancel(*args):
            record(*args)
            loop.call_soon_threadsafe(task.cancel)

        monkeypatch.setattr(api, "_record_attempts", cancel)
        with pytest.raises(asyncio.CancelledError):
            await api.dispatch_chat(chat_runs.internal_request(uid), {"id": uid},
                                    {"model": "qwen3", "messages": [{"role": "user", "content": "hi"}]})

    asyncio.run(go())
    assert [(r["request_status"], r["count_request"], r["total_tokens"]) for r in events()] == [
        ("failed", 0, 0), ("cancelled", 1, 12)]


def test_endpoint_facts_follow_the_version_serving_each_user(fresh_db, upstream, monkeypatch):
    monkeypatch.setattr(settings, "user_endpoints_enabled", True)
    owner, borrower = quick_user("owner@core.test"), quick_user("borrower@core.test")
    sid = source("endpoint", {"slug": "gpu", "owner": owner, "latest": {"url": "https://new.test"},
                              "approved": {"url": "https://old.test"}})
    src = sources.get(sid)
    model = "ep/gpu/m"
    for host, inputs, window in [("old", ["text", "image"], 8192), ("new", ["text"], 65536)]:
        row = {"id": "m", "architecture": {"input_modalities": inputs}, "max_model_len": window}
        upstream.on("GET", f"{host}.test/models", httpx.Response(200, json={"data": [row]}))

    assert asyncio.run(src.models(user_id=borrower)) == [model]
    upstream.on("POST", "new.test/chat/completions", httpx.Response(200, json=completion()))
    image = {"type": "image_url", "image_url": {"url": "https://image.test/photo.jpg"}}
    body = {"model": model, "messages": [{"role": "user", "content": [image]}]}
    response = asyncio.run(api.dispatch_chat(chat_runs.internal_request(owner), {"id": owner}, body))
    assert response.status_code == 200 and response.headers["X-Fuse-Images-Omitted"] == "1"
    for uid, vision, window in [(borrower, True, 8192), (owner, False, 65536)]:
        assert model_caps.image_input("endpoint", model, user_id=uid) is vision
        assert context_meter.standing_meter([], model=model, user_id=uid)["limit"] == window
    custom_endpoint.forget(sid)
    for uid in (owner, borrower):
        assert model_caps.image_input("endpoint", model, user_id=uid) is None
        assert context_meter.cached_window("endpoint", model, user_id=uid) is None


def test_unconfigured_ollama_is_empty_but_a_failed_catalog_is_unavailable(fresh_db, upstream):
    uid = quick_user()
    sid = sources.ensure_ollama_source()
    body = {"model": "nonexistent", "messages": [{"role": "user", "content": "hi"}]}

    def status():
        with pytest.raises(HTTPException) as caught:
            asyncio.run(api.invoke_chat(chat_runs.internal_request(uid), {"id": uid}, body))
        return caught.value.status_code

    assert status() == 404 and not upstream.requests
    key(sid, "ollama-site-key")
    sources.invalidate_model_cache("ollama")
    upstream.on("GET", "/tags", httpx.Response(503))
    assert status() == 503


def test_turned_off_pool_stays_empty_but_a_locked_pool_has_a_preview(fresh_db, upstream):
    uid = quick_user()
    source("grok")
    model_prefs.set_all(uid, "grok", False)

    def families(allowed):
        gates = Access.fixed(uid, {"grok": allowed})
        groups = asyncio.run(sources.models_by_source(user_id=uid, access=gates))
        access = {kind: gates.state(kind) for kind in pool_policy.POOL_KINDS}
        return models._families({"id": uid}, groups, access, {"user_key": False}, None, None)

    assert families(True) == ([], [])
    available, locked = families(False)
    assert not available and any(g["type"] == "grok" and g["models"] for g in locked)
