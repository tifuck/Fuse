"""Thinking-mode history as received by the upstream, after projection and routing."""
import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app import chat_history, chats
from app.sources import custom_endpoint, keyed, nanogpt, openrouter, refuseless
from tests.core.helpers import quick_user, run_async, run_turn
from tests.core.runs._support import fake_tools

from ._support import delta, key, route, source, sse_response

TOOLS = [{"type": "function", "function": {"name": "web_search"}}]
CALL = {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": '{"query":"a"}'}}


def _call(cid, query):
    call = {**CALL, "id": cid, "index": 0, "function": {**CALL["function"], "arguments": query}}
    return {"choices": [{"index": 0, "delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]}


@pytest.mark.parametrize("model", [
    "refuseless/deepseek-v4.1-flash-1214", "deepseek/deepseek-flash", "openrouter/deepseek/deepseek-v4-pro", "alias",
])
def test_deepseek_stream_through_two_tool_rounds_and_next_turn(fresh_db, upstream, model):
    uid = quick_user()
    if model.startswith("refuseless/"):
        sid = refuseless.ensure_refuseless_source()
        catalog = {"data": [{"id": refuseless.upstream_id(model), "reasoning_efforts": ["off", "high"]}]}
        refuseless._catalog = (time.time(), refuseless.parse_catalog(catalog))
        cid = refuseless.save_key(sid, "rl-key-aaaaaaaa", uid)
        refuseless.store_billing(cid, refuseless.parse_credits({"balance": 5, "available": 5}))
    elif model.startswith("openrouter/"):
        key(openrouter.ensure_openrouter_source(), "sk-or-personal", owner=uid, extra={"role": "user", "api_key": "sk-or-personal"})
        catalog = {"data": [{"id": openrouter.upstream_id(model), "pricing": {"prompt": "0.000001"}}]}
        upstream.on("GET", "openrouter.ai/api/v1/models", httpx.Response(200, json=catalog))
    elif model == "alias":
        sid = source("openai", {"base_url": "https://up.test"})
        key(sid, "sk-upstream-personal")
        route(model, sid, "deepseek-flash")
    else:
        key(keyed.ensure_source("deepseek"), "sk-deepseek-personal", owner=uid)
    thought = {"reasoning_content": "one "}
    if model.startswith("openrouter/"):
        thought["reasoning_details"] = [{"type": "reasoning.text", "text": "one two", "index": 0}]
    upstream.on("POST", "/chat/completions",
                sse_response({"choices": [{"delta": thought}]},
                             {"choices": [{"delta": {"reasoning_content": "two"}}]}, _call("c1", '{"query":"a"}')),
                sse_response(delta("Checking."), _call("c2", '{"query":"b"}')),
                sse_response({"choices": [{"delta": {"reasoning": "final thought"}}]}, delta("done")),
                sse_response(delta("ok")))
    thread = chats.create_thread(uid, model=model, tools=["web_search"])
    with fake_tools() as tools, patch("app.chat_runtime.generate_thread_title", new_callable=AsyncMock, return_value=""):
        tid, run = run_async(run_turn(uid, "check", thread=thread))
        assert run["status"] == "completed"
        _, run = run_async(run_turn(uid, "again", thread=chats.get_thread(uid, tid)))
        assert run["status"] == "completed"
    assert len(tools.calls) == 2
    requests = upstream.sent("/chat/completions")
    assert len(requests) == 4
    for i, body in enumerate(requests):
        assert body["tools"]
        rows = [m for m in body["messages"] if m["role"] == "assistant"]
        assert [m.get("reasoning_content") for m in rows] == ["one two", "", "final thought"][:i]
        assert all("_fuse_reasoning_model" not in m for m in rows)
        if rows and "reasoning_details" in thought:
            assert rows[0]["reasoning_details"] == thought["reasoning_details"]


@pytest.mark.parametrize("provider", ["nanogpt", "refuseless", "deepseek", "opencode_go", "opencode_zen", "lyber", "routerplus"])
def test_deepseek_repairs_projected_history_only_for_thinking_with_tools(provider):
    model = "deepseek-v4.1-flash"
    history = [
        {"role": "user", "content": "start"},
        {"role": "assistant", "content": "done", "reasoning_content": "private", "_fuse_reasoning_model": "mimo-v2"},
        {"role": "user", "content": "again"},
        {"role": "assistant", "content": "checking", "tool_calls": [CALL], "reasoning_content": None,
         "_fuse_reasoning_model": model},
        {"role": "tool", "tool_call_id": "c1", "content": "result"},
    ]
    messages = chat_history.for_model(history, model)

    def send(**options):
        body = {"model": model, "messages": messages, **options}
        rec = {"reasoning_efforts": ["none", "high"]}
        if provider == "nanogpt":
            return nanogpt.chat_payload(body, "deepseek/" + model, rec, owner=False)
        if provider == "refuseless":
            return refuseless.chat_payload(body, model, rec)
        return keyed.prepare(keyed.preset(provider), body)

    sent = send(tools=TOOLS)["messages"]
    assert [m.get("reasoning_content") for m in sent] == [None, "", None, "", None]
    assert "reasoning_content" not in messages[1] and messages[3]["reasoning_content"] is None
    assert history[1]["reasoning_content"] == "private"
    assert send()["messages"][1].get("reasoning_content") is None
    if provider in ("refuseless", "nanogpt", "deepseek", "lyber"):
        off = send(tools=TOOLS, reasoning_effort="none")
        assert off["messages"][3].get("reasoning_content") is None


@pytest.mark.parametrize("provider, model, missing", [
    ("moonshot", "kimi-k3.1-pro", ""), ("opencode_go", "mimo-v2.6-pro", ""),
    ("opencode_zen", "glm-5.4", None), ("minimax", "MiniMax-M4", None),
    ("fireworks", "accounts/fireworks/models/deepseek-v4p1-flash", ""),
    ("together", "moonshotai/Kimi-K3", ""),
])
def test_keyed_replay_honors_the_target_model_contract(provider, model, missing):
    messages = [{"role": "assistant", "content": "ok", "reasoning_content": "keep", "claude_thinking": [{}]},
                {"role": "assistant", "content": "", "tool_calls": [CALL]}]
    body = {"model": model, "tools": TOOLS, "messages": messages}
    sent = keyed.prepare(keyed.preset(provider), body)["messages"]
    assert sent[0] == {"role": "assistant", "content": "ok", "reasoning_content": "keep"}
    assert sent[1].get("reasoning_content") == missing
    strict = keyed.prepare(keyed.preset(provider), {**body, "model": "other-model"})["messages"]
    assert all("reasoning_content" not in m for m in strict)


def test_reasoning_alias_and_provider_boundaries():
    message = {"role": "assistant", "content": "ok", "reasoning": "  keep exactly\n"}
    body = {"model": "deepseek-flash", "tools": TOOLS, "messages": [message]}
    sent = keyed.prepare(keyed.preset("deepseek"), body)
    assert sent["messages"][0] == {"role": "assistant", "content": "ok", "reasoning_content": message["reasoning"]}
    endpoint = custom_endpoint.EndpointSource({"id": -1, "name": "test"}, {"owner": 1}, [])
    assert endpoint.prepare(body, 1)["messages"] == sent["messages"]
    strict = keyed.prepare(keyed.preset("openai_api"), body)
    assert strict["messages"] == [{"role": "assistant", "content": "ok"}]
    off = keyed.prepare(keyed.preset("deepseek"), {**body, "thinking": {"type": "disabled"}})
    assert off["thinking"] == {"type": "disabled"} and off["messages"] == strict["messages"]


def test_disabled_thinking_and_structured_reasoning_are_not_shadowed_by_empty_text():
    message = {"role": "assistant", "content": "checked", "tool_calls": [CALL]}
    body = {"tools": TOOLS, "messages": [message]}
    sent = nanogpt.chat_payload({**body, "reasoning": {"enabled": False}}, "deepseek/deepseek-v4-pro", {}, owner=True)
    assert sent["messages"] == [message]
    sent = refuseless.chat_payload(body, "deepseek-flash", {"reasoning_default": "none"})
    assert sent["messages"] == [message]
    details = {**message, "reasoning_details": [{"type": "reasoning.encrypted", "data": "opaque"}]}
    sent = nanogpt.chat_payload({**body, "messages": [details]}, "deepseek/deepseek-v4-pro", {}, owner=True)
    assert sent["messages"] == [details]
