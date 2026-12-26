"""Keyed (API-key) providers: whose key a request uses, what reaches the wire
(fields stripped, efforts mapped, each auth header style), key validation and
storage, per-user listing, and the Anthropic Messages adapter.
"""
import asyncio
import json
from types import SimpleNamespace

import httpx
from pytest import fixture

import app.sources as sources
from app import api, chat_runs, db
from app.providers.protocols import anthropic_messages
from app.sources import keyed
from tests.core.helpers import quick_user

from ._support import completion, drain, events, frames_of, key

MSG = [{"role": "user", "content": "hi"}]


def _site_access(sid, level):
    db.execute("UPDATE sources SET config=? WHERE id=?", (json.dumps({"site_access": level}), sid))


def _chat(sid, uid, body, session_id=None):
    src = sources.get(sid)
    return asyncio.run(src.chat({"messages": MSG, **body}, user_id=uid, session_id=session_id))


def _bearers(upstream, fragment):
    return [h.get("authorization") for h in upstream.headers(fragment)]


@fixture
def deepseek(fresh_db, upstream):
    sid = keyed.ensure_source("deepseek")
    alice, bob = quick_user("alice@core.test"), quick_user("bob@core.test")
    upstream.on("POST", "api.deepseek.com/chat/completions", httpx.Response(200, json=completion()))
    return sid, alice, bob


def test_a_personal_key_serves_only_its_owner_and_comes_before_site_keys(deepseek, upstream):
    sid, alice, bob = deepseek
    key(sid, "sk-alice-personal", owner=alice)
    key(sid, "sk-site-shared-1")

    # Site keys serve nobody until the admin opens them.
    assert _chat(sid, bob, {"model": "deepseek-chat"}).status == 403
    assert _chat(sid, alice, {"model": "deepseek-chat"}).status == 200
    assert _bearers(upstream, "deepseek") == ["Bearer sk-alice-personal"]

    _site_access(sid, "everyone")
    assert _chat(sid, bob, {"model": "deepseek-chat"}).status == 200
    assert _chat(sid, alice, {"model": "deepseek-chat"}).status == 200
    # Bob never gets Alice's key; Alice still starts on her own.
    assert _bearers(upstream, "deepseek")[1:] == ["Bearer sk-site-shared-1", "Bearer sk-alice-personal"]


def test_a_router_takes_the_users_provider_order_as_a_model_suffix(fresh_db, upstream):
    from app.providers import model_prefs

    sid = keyed.ensure_source("huggingface")
    alice = quick_user("alice@core.test")
    key(sid, "hf_alice_personal", owner=alice)
    upstream.on("POST", "router.huggingface.co/v1/chat/completions", httpx.Response(200, json=completion()))

    assert model_prefs.sorts("huggingface") == ("", "price", "throughput") and model_prefs.sorts("deepseek") == ("",)
    _chat(sid, alice, {"model": "org/model"})
    model_prefs.set_group(alice, "huggingface", "all", True)
    assert model_prefs.set_sort(alice, "huggingface", "price") == "price"
    assert model_prefs.load(alice, "huggingface")["groups"] == {"all": True}  # other choices stay
    result = _chat(sid, alice, {"model": "org/model"})
    _chat(sid, alice, {"model": "org/model:novita"})  # a provider the caller named is left alone

    assert [b["model"] for b in upstream.sent("router.huggingface.co")] == ["org/model", "org/model:cheapest", "org/model:novita"]
    assert result.model == "org/model"


def test_lyber_never_gets_parallel_tool_calls_and_gets_its_models_own_efforts(fresh_db, upstream):
    uid = quick_user()
    sid = keyed.ensure_source("lyber")
    key(sid, "lyber_prepaid_personal", owner=uid)
    upstream.on("POST", "api.lyber.ai/v1/chat/completions", httpx.Response(200, json=completion()))
    _chat(sid, uid, {"model": "deepseek-v4.1-flash-1017-abliterated", "parallel_tool_calls": True, "reasoning_effort": "medium"})
    sent = upstream.sent("api.lyber.ai")[0]
    assert "parallel_tool_calls" not in sent and sent["reasoning_effort"] == "high"

    upstream.on("GET", "/credits/serving-limits", httpx.Response(200, json={"requests_per_minute": 300}))
    upstream.on("GET", "/credits/limits", httpx.Response(200, json={"month_start": "2026-12-01T00:00:00+00:00",
                                                                     "account": {"committed_micro": 30_000_000}}))
    upstream.on("GET", "/credits", httpx.Response(200, json={"available_micro_usdc": 90_000_000}))
    row = db.fetchone("SELECT * FROM credentials WHERE source_id=?", (sid,))
    stored = asyncio.run(keyed.refresh_usage(keyed.preset("lyber"), row))
    assert (stored["plan_type"], stored["windows"][0]["percent"], stored["last_error"]) == ("pro", 25.0, "")
    assert {h.get("authorization") for h in upstream.headers("/credits", method="GET")} == {"Bearer lyber_prepaid_personal"}


def test_site_access_admins_opens_site_keys_to_admins_only(deepseek):
    sid, alice, _bob = deepseek
    admin = quick_user("admin@core.test", admin=True)
    key(sid, "sk-site-shared-1")
    _site_access(sid, "admins")
    assert keyed.access_states(admin)["deepseek"] == {"ok": True, "reason": "site"}
    assert keyed.access_states(alice)["deepseek"] == {"ok": False, "reason": "none"}


def test_the_wire_body_drops_fuse_fields_and_maps_efforts(fresh_db, upstream):
    uid = quick_user()
    openai = keyed.ensure_source("openai_api")
    deepseek = keyed.ensure_source("deepseek")
    key(openai, "sk-openai-personal", owner=uid)
    key(deepseek, "sk-deepseek-personal", owner=uid)
    upstream.on("POST", "/chat/completions", httpx.Response(200, json=completion()))
    history = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "ok", "reasoning_content": "thought", "claude_thinking": [{"signature": "s"}]},
        {"role": "user", "content": "again"},
    ]
    body = {"messages": history, "reasoning_effort": "xhigh", "thinking": {"type": "enabled"}, "reasoning": {"effort": "high"}}

    assert _chat(openai, uid, {**body, "model": "gpt-5.1"}, session_id="s1").status == 200
    assert _chat(openai, uid, {**body, "model": "gpt-4o"}).status == 200
    assert _chat(deepseek, uid, {**body, "model": "deepseek-chat"}, session_id="s1").status == 200
    gpt5, gpt4o = upstream.sent("api.openai.com")
    (ds,) = upstream.sent("api.deepseek.com")
    assert gpt5["reasoning_effort"] == "high"  # nearest level the model takes
    assert "reasoning_effort" not in gpt4o and "reasoning_effort" not in ds  # no known levels: none sent
    for sent in (gpt5, gpt4o, ds):
        assert "thinking" not in sent and "reasoning" not in sent
        assert sent["messages"][1] == {"role": "assistant", "content": "ok"}
    assert "prompt_cache_key" in gpt5 and "prompt_cache_key" not in ds


def test_opencode_go_gets_the_chats_session_and_reads_plan_usage_with_the_key(fresh_db, upstream):
    sid = keyed.ensure_source("opencode_go")
    uid = quick_user()
    cid = key(sid, "sk-go-personal", owner=uid)
    upstream.on("POST", "opencode.ai/inference/go/openai/v1/chat/completions", httpx.Response(200, json=completion()))
    upstream.on("GET", "opencode.ai/inference/go/v1/usage", httpx.Response(200, json={"usage": {
        "rolling": {"status": "ok", "percent": 30, "resetsAt": "2099-01-01T05:00:00.000Z"},
        "weekly": {"status": "rate-limited", "percent": 100, "resetsAt": "2099-01-05T00:00:00.000Z"},
        "monthly": {"status": "ok", "percent": 50, "resetsAt": "2099-02-01T00:00:00.000Z"}}}))

    assert _chat(sid, uid, {"model": "deepseek-v4.1-flash"}, session_id="s1").status == 200
    assert _chat(sid, uid, {"model": "deepseek-v4.1-flash"}).status == 200
    # Go rejects a request without a session (MissingSessionID): one is always sent.
    first, second = upstream.headers("opencode.ai")
    assert first.get("x-opencode-session") == "s1" and second.get("x-opencode-session")
    assert first.get("user-agent") == "fuse/1.0"

    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cid,))
    stored = asyncio.run(keyed.refresh_usage(keyed.preset("opencode_go"), row))
    assert [(w["label"], w["percent"]) for w in stored["windows"]] == [("5-hour", 30), ("Weekly", 100), ("Monthly", 50)]
    assert upstream.headers("inference/go/v1/usage", method="GET")[0].get("authorization") == "Bearer sk-go-personal"
    assert keyed.parse_usage({"type": "error", "error": {"type": "EntitlementError"}}) is None


def test_opencode_go_lists_only_chat_models_with_their_catalog_windows(fresh_db, upstream):
    from app import context_meter

    sid = keyed.ensure_source("opencode_go")
    uid = quick_user()
    key(sid, "sk-go-personal", owner=uid)
    upstream.on("GET", "opencode.ai/inference/go/v1/models", httpx.Response(200, json={"data": [
        {"id": "deepseek-v4.1-flash", "type": "chat", "limit": {"context": 1000000, "output": 384000}},
        {"id": "kimi-k3.1-pro", "type": "chat", "limit": {"context": 1048576, "output": 1048576}},
        {"id": "jev-1.14", "type": "decision", "limit": {"context": 64000}},
        {"id": "qwen3-embedding-8b", "type": "embedding", "limit": {"context": 32768, "output": 0}}]}))

    assert sorted(asyncio.run(sources.models_union(user_id=uid))) == ["opencode-go/deepseek-v4.1-flash", "opencode-go/kimi-k3.1-pro"]
    # A chat run looks the window up by the upstream id, the page by the public one.
    assert context_meter.window_for("opencode-go/deepseek-v4.1-flash", "opencode_go") == 1_000_000
    assert context_meter.window_for("kimi-k3.1-pro", "opencode_go") == 1_048_576


def test_catalog_windows_outlive_a_restart_and_the_meter_cache(fresh_db, upstream, monkeypatch):
    from app import context_meter

    sid = keyed.ensure_source("opencode_go")
    uid = quick_user()
    key(sid, "sk-go-personal", owner=uid)
    upstream.on("GET", "opencode.ai/inference/go/v1/models", httpx.Response(200, json={"data": [
        {"id": "kimi-k3.1-pro", "type": "chat", "limit": {"context": 1048576}}]}))
    asyncio.run(sources.models_union(user_id=uid))

    # A restart (or the meter's 6-hour expiry) forgets every learned window.
    monkeypatch.setattr(context_meter, "_WINDOW_CACHE", {})
    monkeypatch.setattr(context_meter, "_STORED", {})
    assert context_meter.window_for("opencode-go/kimi-k3.1-pro", "opencode_go") == 1_048_576
    assert context_meter.window_for("kimi-k3.1-pro", "opencode_go") == 1_048_576


def test_listing_follows_each_users_own_key_and_hides_non_chat_models(fresh_db, upstream):
    sid = keyed.ensure_source("openai_api")
    alice, bob = quick_user("alice@core.test"), quick_user("bob@core.test")
    key(sid, "sk-openai-personal", owner=alice)
    upstream.on("GET", "api.openai.com/v1/models",
                httpx.Response(200, json={"data": [{"id": "gpt-5.1"}, {"id": "text-embedding-3-large"}]}))

    assert asyncio.run(sources.models_union(user_id=alice)) == ["openai/gpt-5.1"]
    assert asyncio.run(sources.models_union(user_id=bob)) == []
    assert sources.reasoning_efforts("openai_api", "openai/gpt-5.1") == ("low", "medium", "high")
    assert sources.reasoning_efforts("openai_api", "openai/gpt-4o") == ()
    # Cached per key: a second listing asks nobody.
    asyncio.run(sources.models_union(user_id=alice))
    assert len(upstream.calls("api.openai.com/v1/models")) == 1


def test_bad_private_catalog_keeps_stale_names_until_short_retry_but_empty_clears(fresh_db, upstream, monkeypatch):
    uid = quick_user()
    sid = keyed.ensure_source("openai_api")
    key(sid, "personal", owner=uid)
    now = 0
    monkeypatch.setattr(keyed, "time", SimpleNamespace(time=lambda: now))
    src = sources.get(sid)
    upstream.on("GET", "/models", *(httpx.Response(200, json=obj) for obj in (
        {"data": [{"id": "gpt-5.1"}]}, {"error": "down"}, {"data": [{}]}, {"data": []})))
    assert asyncio.run(src.models(user_id=uid)) == ["openai/gpt-5.1"]
    now += keyed.CATALOG_TTL
    for calls in (2, 3):
        for _ in range(2):
            assert asyncio.run(src.models(user_id=uid)) == ["openai/gpt-5.1"]
        assert len(upstream.requests) == calls
        now += keyed.FAILED_TTL
    assert asyncio.run(src.models(user_id=uid)) == []
    now += keyed.FAILED_TTL
    assert src.cached_models(uid, fresh=True) == []


def test_catalog_stops_reading_past_the_limit(fresh_db, upstream, monkeypatch):
    from app.sources import openai_compat

    class Huge(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b" " * 101
            raise AssertionError("catalog read past cap")

    monkeypatch.setattr(openai_compat, "CATALOG_BYTES", 100)
    response = httpx.Response(200, stream=Huge())
    upstream.on("GET", "/models", response)
    assert asyncio.run(keyed.fetch_models(keyed.preset("openai_api"), "personal")) is None
    assert response.is_closed


def test_a_key_is_validated_without_echoing_it_and_never_linked_twice(fresh_db, upstream):
    alice, bob = quick_user("alice@core.test"), quick_user("bob@core.test")
    upstream.on("GET", "api.deepseek.com/models",
                httpx.Response(401, json={"error": {"message": "bad key sk-rejected-12345"}}),
                httpx.Response(200, json={"data": [{"id": "deepseek-chat"}]}))

    cid, err = asyncio.run(keyed.store_key("deepseek", "sk-rejected-12345", user_id=alice))
    assert cid is None and err == "DeepSeek rejected this key." and "sk-" not in err
    assert asyncio.run(keyed.store_key("deepseek", "short", user_id=alice)) == (None, "Enter a DeepSeek API key.")

    cid, err = asyncio.run(keyed.store_key("deepseek", "sk-good-key-12345", user_id=alice, label="mine"))
    assert cid and not err
    assert upstream.headers("api.deepseek.com/models", "GET")[-1]["authorization"] == "Bearer sk-good-key-12345"
    calls = len(upstream.calls("api.deepseek.com/models"))
    assert asyncio.run(keyed.store_key("deepseek", "sk-good-key-12345", user_id=bob)) == (
        None, "That key is already linked to another account.")
    assert len(upstream.calls("api.deepseek.com/models")) == calls  # refused before any request
    # Re-adding (or replacing) your key keeps one row per key type.
    again, err = asyncio.run(keyed.store_key("deepseek", "sk-good-key-67890", user_id=alice))
    assert again == cid and not err
    assert not keyed.remove_key("deepseek", cid, user_id=bob)
    assert keyed.remove_key("deepseek", cid, user_id=alice)
    assert keyed.access_states(alice)["deepseek"]["ok"] is False


def test_a_key_another_user_saves_during_its_check_is_not_linked_twice(fresh_db, monkeypatch):
    alice, bob = quick_user("alice@core.test"), quick_user("bob@core.test")
    raced = {}

    async def racing_check(p, key, region=""):
        if not raced:
            raced["bob"] = None
            raced["bob"] = await keyed.store_key("deepseek", key, user_id=bob)
        return ""

    monkeypatch.setattr(keyed, "validate_key", racing_check)
    assert asyncio.run(keyed.store_key("deepseek", "sk-good-key-12345", user_id=alice)) == (
        None, "That key is already linked to another account.")
    rows = db.fetchall("SELECT id, donated_by FROM credentials WHERE source_id=?", (keyed.ensure_source("deepseek"),))
    assert [(r["id"], r["donated_by"]) for r in rows] == [(raced["bob"][0], bob)]


def test_an_unreachable_or_failing_check_says_so_without_the_body(fresh_db, upstream):
    upstream.on("GET", "api.groq.com/openai/v1/models", httpx.ConnectError("down"),
                httpx.Response(500, text="internal sk-groq-secret"))
    uid = quick_user()
    assert asyncio.run(keyed.store_key("groq", "gsk-groq-secret", user_id=uid))[1].startswith("Could not reach Groq")
    assert asyncio.run(keyed.store_key("groq", "gsk-groq-secret", user_id=uid)) == (
        None, "Groq could not check the key (HTTP 500).")


def test_regions_pick_the_base_url(fresh_db, upstream):
    uid = quick_user()
    upstream.on("GET", "api.minimaxi.com/v1/models", httpx.Response(200, json={"data": []}))
    upstream.on("POST", "api.minimaxi.com/v1/chat/completions", httpx.Response(200, json=completion()))
    cid, err = asyncio.run(keyed.store_key("minimax", "mm-plan-key-12345", user_id=uid, method="m_plan", region="cn"))
    assert cid and not err
    assert _chat(keyed.ensure_source("minimax"), uid, {"model": "MiniMax-M3"}).status == 200
    assert upstream.calls("api.minimaxi.com/v1/chat/completions")


def _anthropic_sse(*events):
    text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, content=text.encode(), headers={"content-type": "text/event-stream"})


REPLY = (
    {"type": "message_start", "message": {"id": "msg_1", "usage": {"input_tokens": 12, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
    {"type": "message_stop"},
)


def test_anthropic_api_keys_use_x_api_key_and_translate_the_stream(fresh_db, upstream):
    uid = quick_user()
    sid = keyed.ensure_source("anthropic")
    key(sid, "sk-ant-personal-1", owner=uid)
    upstream.on("POST", "api.anthropic.com/v1/messages", _anthropic_sse(*REPLY))

    result = _chat(sid, uid, {"model": "claude-x", "stream": True, "reasoning_effort": "high"})
    frames = frames_of(asyncio.run(drain(result.stream)))
    (headers,) = upstream.headers("api.anthropic.com/v1/messages")
    assert headers["x-api-key"] == "sk-ant-personal-1" and "authorization" not in headers
    assert headers["anthropic-version"] == "2023-06-01"
    (sent,) = upstream.sent("api.anthropic.com/v1/messages")
    assert sent["model"] == "claude-x" and "system" not in sent and "thinking" not in sent
    assert {f["model"] for f in frames} == {"anthropic/claude-x"}
    assert "".join(f["choices"][0]["delta"].get("content") or "" for f in frames if f["choices"]) == "hello"
    assert result.stream.usage["prompt_tokens"] == 12


def test_anthropic_errors_keep_the_reason_and_a_rejected_key_fails_over(fresh_db, upstream):
    uid = quick_user()
    sid = keyed.ensure_source("anthropic")
    key(sid, "sk-ant-personal-1", owner=uid)
    key(sid, "sk-ant-site-key-1")
    _site_access(sid, "everyone")
    upstream.on("POST", "api.anthropic.com/v1/messages",
                httpx.Response(401, json={"type": "error", "error": {"type": "authentication_error", "message": "invalid x-api-key"}}),
                _anthropic_sse(*REPLY))
    result = _chat(sid, uid, {"model": "claude-x"})
    assert result.status == 200 and result.body["choices"][0]["message"]["content"] == "hello"
    assert result.body["model"] == "anthropic/claude-x"
    assert [a["status"] for a in result.attempts] == [401]


def test_anthropic_broken_rejection_keeps_status_key_and_closes(fresh_db, upstream):
    class Broken(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"error":'
            raise httpx.ReadError("lost connection")

    uid = quick_user()
    sid = keyed.ensure_source("anthropic")
    cid = key(sid, "personal", owner=uid)
    response = httpx.Response(429, stream=Broken(), headers={"retry-after": "8"})
    upstream.on("POST", "/messages", response)
    result = _chat(sid, uid, {"model": "claude-x"})
    assert (result.status, result.credential_id, response.is_closed) == (429, cid, True)
    assert result.response_headers == {"Retry-After": "8"}


def test_a_translated_anthropic_stream_records_one_row_with_the_cache_inside_the_prompt(fresh_db, upstream):
    uid = quick_user()
    sid = keyed.ensure_source("anthropic")
    key(sid, "sk-ant-personal-1", owner=uid)
    upstream.on("GET", "api.anthropic.com/v1/models", httpx.Response(200, json={"data": [{"id": "claude-x"}]}))
    start = {"type": "message_start", "message": {"id": "msg_1", "usage": {
        "input_tokens": 12, "output_tokens": 1, "cache_read_input_tokens": 900, "cache_creation_input_tokens": 50}}}
    upstream.on("POST", "api.anthropic.com/v1/messages", _anthropic_sse(start, *REPLY[1:]))
    body = {"model": "anthropic/claude-x", "stream": True, "messages": MSG}

    async def go():
        response = await api.dispatch_chat(chat_runs.internal_request(uid), {"id": uid}, body)
        return response.status_code, await drain(response.body_iterator)

    status, raw = asyncio.run(go())

    assert status == 200 and b"hello" in raw
    (row,) = events()
    assert (row["prompt_tokens"], row["cached_tokens"], row["cache_write_tokens"]) == (12 + 900 + 50, 900, 50)
    assert (row["output_tokens"], row["usage_status"], row["request_status"]) == (3, "complete", "success")


def test_anthropic_refuses_file_parts_before_posting_the_text(fresh_db, upstream):
    uid = quick_user()
    sid = keyed.ensure_source("anthropic")
    key(sid, "sk-ant-personal-1", owner=uid)
    parts = [{"type": "text", "text": "inspect"}, {"type": "input_file", "file_id": "f1"}]
    result = _chat(sid, uid, {"model": "claude-x", "messages": [{"role": "user", "content": parts}]})
    assert result.status == 400 and "file" in result.body["error"]["message"]
    assert not upstream.requests


def test_anthropic_stop_sequences_preserve_length_and_count():
    stops = ["a" * 64 + "b", "two", "three", "four", "five"]
    payload = anthropic_messages.build_payload({"messages": MSG, "stop": stops}, "claude-x")
    assert payload["stop_sequences"] == stops


def test_the_anthropic_payload_has_no_subscription_shaping():
    body = {
        "messages": [
            {"role": "system", "content": "be brief"},
            {"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "claude_thinking": [{"thinking": "t", "signature": "sig"}],
             "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "grep", "arguments": "{\"q\": 1}"}}]},
            {"role": "tool", "tool_call_id": "call_1", "content": "found"},
        ],
        "tools": [{"type": "function", "function": {"name": "grep", "parameters": {"type": "object"}}}],
        "tool_choice": "required", "temperature": 0.3, "top_p": 0.9, "stop": "END", "max_tokens": 500,
    }
    payload = anthropic_messages.build_payload(body, "claude-x")
    assert payload["system"] == [{"type": "text", "text": "be brief", "cache_control": {"type": "ephemeral"}}]
    assert [m["role"] for m in payload["messages"]] == ["user", "assistant", "user"]
    assert [b["type"] for b in payload["messages"][1]["content"]] == ["tool_use"]  # thinking dropped
    assert payload["messages"][2]["content"][0]["type"] == "tool_result"
    assert payload["tools"] == [{"name": "grep", "description": "", "input_schema": {"type": "object"},
                                 "cache_control": {"type": "ephemeral"}}]
    assert payload["tool_choice"] == {"type": "any"}
    assert (payload["max_tokens"], payload["temperature"], payload["stop_sequences"]) == (500, 0.3, ["END"])
    assert "top_p" not in payload


def test_each_catalogs_own_window_field_becomes_the_window(fresh_db):
    from app import context_meter

    rows = {
        "anthropic": {"id": "claude-opus-5-5", "max_input_tokens": 1000000},
        "deepseek": {"id": "deepseek-v4.1-flash", "context_window": 1000000},
        "mistral": {"id": "mistral-large-3", "max_context_length": 262144},
        "deepinfra": {"id": "Qwen/Qwen3.5-27B", "metadata": {"context_length": 262144}},
        # The router may pick any host: the smallest window.
        "huggingface": {"id": "deepseek-ai/DeepSeek-V4.1-Flash-1214", "providers": [
            {"provider": "a", "context_length": 1048576}, {"provider": "b", "context_length": 262144}]},
    }
    for type_id, row in rows.items():
        p = keyed.preset(type_id)
        assert keyed.parse_catalog(p, {"data": [row]}) == [p.public_prefix + row["id"]]
    assert context_meter.window_for("anthropic/claude-opus-5-5", "anthropic") == 1_000_000
    assert context_meter.window_for("deepseek-v4.1-flash", "deepseek") == 1_000_000
    assert context_meter.window_for("mistral/mistral-large-3", "mistral") == 262_144
    assert context_meter.window_for("Qwen/Qwen3.5-27B", "deepinfra") == 262_144
    assert context_meter.window_for("huggingface/deepseek-ai/DeepSeek-V4.1-Flash-1214", "huggingface") == 262_144


def test_gemini_native_limits_only_fill_gaps_in_the_callable_list(fresh_db, upstream, monkeypatch):
    from app import context_meter

    monkeypatch.setattr(context_meter, "_WINDOW_CACHE", {})
    sid = keyed.ensure_source("gemini")
    uid = quick_user()
    key(sid, "sk-gemini-personal", owner=uid)
    upstream.on("GET", "/v1beta/openai/models", httpx.Response(200, json={"data": [
        {"id": "models/gemini-pro"}, {"id": "gemini-small", "context_length": 65536}]}))
    upstream.on("GET", "/v1beta/models", httpx.Response(200, json={"models": [
        {"name": "models/gemini-pro", "inputTokenLimit": 1048576, "outputTokenLimit": 8192},
        {"name": "models/gemini-small", "inputTokenLimit": 99999},
        {"name": "models/private", "inputTokenLimit": 8192}]}))

    assert sorted(asyncio.run(sources.models_union(user_id=uid))) == ["gemini/gemini-pro", "gemini/gemini-small"]
    [headers] = upstream.headers("/v1beta/models", "GET")
    assert headers["x-goog-api-key"] == "sk-gemini-personal" and "authorization" not in headers
    assert context_meter.window_for("gemini-pro", "gemini") == 1_048_576
    assert context_meter.window_for("gemini/gemini-small", "gemini") == 65_536
    assert context_meter.cached_window("gemini", "private") is None
    context_meter.forget_stored()
    context_meter._WINDOW_CACHE.clear()
    assert context_meter.window_for("gemini/gemini-pro", "gemini") == 1_048_576


def test_cerebras_public_limits_need_no_secret_and_survive_an_outage(fresh_db, upstream, monkeypatch):
    from app import context_meter

    monkeypatch.setattr(context_meter, "_WINDOW_CACHE", {})
    p = keyed.preset("cerebras")
    upstream.on("GET", "api.cerebras.ai/v1/models", httpx.Response(200, json={"data": [{"id": "gpt-oss-120b"}]}))
    upstream.on("GET", "/public/v1/models", httpx.Response(200, json={"data": [
        {"id": "gpt-oss-120b", "limits": {"max_context_length": 131072, "max_completion_tokens": 40960}}]}),
        httpx.ReadTimeout("unavailable"))
    for _ in range(2):
        assert asyncio.run(keyed.fetch_models(p, "sk-cerebras")) == ["cerebras/gpt-oss-120b"]
        assert context_meter.window_for("gpt-oss-120b", "cerebras") == 131_072
    assert all("authorization" not in h for h in upstream.headers("/public/v1/models", "GET"))


def test_fireworks_reads_paged_limits_without_adding_unlisted_models(fresh_db, upstream):
    from app import context_meter

    p = keyed.preset("fireworks")
    mid = "accounts/fireworks/models/example"
    upstream.on("GET", "/inference/v1/models", httpx.Response(200, json={"data": [{"id": mid}]}))
    upstream.on("GET", "/v1/accounts/fireworks/models",
                httpx.Response(200, json={"models": [{"name": "other", "contextLength": 4096}], "nextPageToken": "a+b"}),
                httpx.Response(200, json={"models": [{"name": mid, "contextLength": 262144}]}))
    assert asyncio.run(keyed.fetch_models(p, "sk-fireworks")) == ["fireworks/" + mid]
    assert "pageToken=a%2Bb" in upstream.calls("/v1/accounts/fireworks/models")[1]
    assert context_meter.window_for("fireworks/" + mid, "fireworks") == 262_144


def test_documented_windows_apply_to_api_snapshots_but_never_override_a_live_limit(fresh_db, monkeypatch):
    from app import context_meter

    monkeypatch.setattr(context_meter, "_WINDOW_CACHE", {})
    monkeypatch.setattr(context_meter.settings, "context_default_window", 64_000)
    assert context_meter.window_for("openai/gpt-5.4-2026-03-05") == 1_050_000
    assert context_meter.window_for("gpt-5.4", "openai_api") == 1_050_000
    assert context_meter.window_for("openai/gpt-4o-mini") == 128_000
    assert context_meter.window_for("minimax/MiniMax-M4-Highspeed") == 1_000_000
    assert context_meter.window_for("DeepSeek-Flash", "minimax") == 1_000_000
    keyed.parse_catalog(keyed.preset("openai_api"), {"data": [{"id": "gpt-5.4", "context_length": 262144}]})
    assert context_meter.window_for("openai/gpt-5.4") == 262_144
    assert context_meter.window_for("gpt-5.4", "openai_api", override=32768) == 32_768


def test_unknown_context_uses_the_configured_budget_without_reporting_it_as_a_limit(fresh_db, monkeypatch):
    from app import context_meter

    monkeypatch.setattr(context_meter.settings, "context_default_window", 92_000)
    for provider in ("openai_api", "openai", "ollama", "openrouter", "nanogpt", "refuseless", "explabs"):
        assert context_meter.model_window("gpt-unknown", provider) is None
        assert context_meter.window_for("gpt-unknown", provider) == 92_000
    prior = {"model": "openai/gpt-5.2", "limit": 128_000}
    assert context_meter.standing_meter([], model=prior["model"], prior=prior)["limit"] == 400_000


def test_a_keyed_model_without_a_catalog_window_is_not_guessed_from_its_name(fresh_db):
    from app import context_meter

    # Cerebras serves gpt-oss at 131k; the gpt- prefix would say 1.05M.
    assert context_meter.window_for("gpt-oss-120b", "cerebras") == context_meter.config().default_window
    # A model Fuse knows keeps its known window on any host.
    assert context_meter.window_for("openai/gpt-5.4-mini", "openai_api") == 400_000
