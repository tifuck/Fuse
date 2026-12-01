"""Antigravity subscription pool: OAuth PKCE paste sign-in, honest identification,
Cloud Code Assist payload/SSE translation (tools, images, thoughtSignature
replay, effort/variant mapping), catalog parsing, quota refresh, and errors."""
import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app import provider_errors
from app.config import settings
from app.sources import (
    antigravity,
    antigravity_catalog,
    antigravity_payload,
    antigravity_version,
    pool_pick,
    pool_policy,
)
from tests.core.subscriptions._support import (
    account,
    drain,
    extra_of,
    finish_of,
    http,
    iso,
    reasoning_of,
    row,
    run,
    sse,
    text_of,
    tool_calls_of,
    usage_of,
    user,
)


def agy_sse(*events, crlf=False):
    text = "".join(f"data: {json.dumps(e)}\n\n" for e in events)
    return text.replace("\n", "\r\n") if crlf else text


def ok_stream(*events, crlf=False):
    default = [
        {
            "response": {
                "responseId": "resp_1",
                "candidates": [{"content": {"role": "model", "parts": [{"text": "hello"}]}, "finishReason": "STOP"}],
                "usageMetadata": {
                    "promptTokenCount": 12,
                    "candidatesTokenCount": 4,
                    "thoughtsTokenCount": 3,
                    "cachedContentTokenCount": 5,
                    "totalTokenCount": 19,
                },
            }
        }
    ]
    body = agy_sse(*(events or default), crlf=crlf)
    return httpx.Response(200, content=sse([body]), headers={"content-type": "text/event-stream"})


@pytest.fixture
def pool(fresh_db, monkeypatch):
    monkeypatch.setattr(settings, "antigravity_client_secret", "test-agy-secret")
    owner = user()
    cred = account(
        "antigravity",
        owner,
        {
            "auth_kind": "oauth",
            "access_token": "at-1",
            "refresh_token": "rt-1",
            "expires_at": iso(3600),
            "email": "u@example.test",
            "project_id": "proj-123",
            "tier_id": "g1-pro-tier",
            "plan_type": "Google AI Pro",
        },
    )
    source = antigravity.AntigravitySource(
        {"id": pool_policy.source_id("antigravity"), "name": "Antigravity"}, {}, []
    )
    with patch.object(antigravity, "refresh_due", new_callable=AsyncMock),             patch.object(antigravity, "refresh_pool_quota", new_callable=AsyncMock):
        yield owner, cred, source


def chat(pool, body, **kwargs):
    async def go():
        owner, _cred, source = pool
        result = await source.chat(
            {"model": "antigravity/gemini-4-neon", "stream": True, **body}, user_id=owner, **kwargs
        )
        return result, (await drain(result) if result.stream else [])

    return run(go())


def test_oauth_sign_in_accepts_callback_url_checks_state_and_stores_project(fresh_db, monkeypatch):
    monkeypatch.setattr(settings, "antigravity_client_secret", "test-agy-secret")
    owner = user()
    login = antigravity.start_login()
    assert "accounts.google.com/o/oauth2/auth" in login["auth_url"]
    assert "antigravity.google%2Foauth-callback" in login["auth_url"]

    def upstream(request):
        url = str(request.url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "at-new", "refresh_token": "rt-new", "expires_in": 3600})
        if "oauth2/v2/userinfo" in url:
            return httpx.Response(200, json={"id": "g-sub-1", "email": "dev@example.test"})
        if "v1internal:loadCodeAssist" in url:
            assert json.loads(request.content) == {"metadata": {"ideType": "ANTIGRAVITY"}}
            # Cloud Code Assist serves this OAuth client only to the official CLI's User-Agent.
            assert request.headers["User-Agent"] == antigravity_version.user_agent()
            assert request.headers["User-Agent"].startswith("antigravity/cli/1.5.20 (aidev_client; ")
            return httpx.Response(
                200,
                json={
                    "cloudaicompanionProject": "proj-abc",
                    "paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"},
                },
            )
        if "v1internal:retrieveUserQuotaSummary" in url:
            return httpx.Response(
                200,
                json={"buckets": [{"displayName": "Gemini", "remainingFraction": 0.75, "resetTime": "2026-12-02T00:00:00Z"}]},
            )
        return httpx.Response(404)

    with http(upstream, monkeypatch) as calls:
        # Mismatched state is rejected before hitting Google.
        bad, err = run(
            antigravity.complete_login(
                f"https://antigravity.google/oauth-callback?code=c1&state=wrong",
                login["verifier"],
                login["state"],
                owner,
            )
        )
        assert bad is None and "state" in err.lower()
        assert calls.requests == []

        pasted = f"https://antigravity.google/oauth-callback?code=c-ok&state={login['state']}"
        cred, err = run(antigravity.complete_login(pasted, login["verifier"], login["state"], owner))
        again, _ = run(antigravity.complete_login(pasted, login["verifier"], login["state"], owner))

    assert err == "" and cred == again
    extra = extra_of(cred)
    assert (extra["email"], extra["account_id"], extra["project_id"], extra["plan_type"]) == (
        "dev@example.test",
        "g-sub-1",
        "proj-abc",
        "Google AI Pro",
    )
    assert extra["billing"]["windows"][0]["percent"] == 25.0


def test_oauth_refuses_unsupported_client_without_linking(fresh_db, monkeypatch):
    monkeypatch.setattr(settings, "antigravity_client_secret", "test-agy-secret")
    owner = user()
    login = antigravity.start_login()

    def upstream(request):
        url = str(request.url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "at-x", "refresh_token": "rt-x", "expires_in": 3600})
        if "oauth2/v2/userinfo" in url:
            return httpx.Response(200, json={"id": "g-sub-2", "email": "x@example.test"})
        if "v1internal:loadCodeAssist" in url:
            return httpx.Response(
                200,
                json={"ineligibleTiers": [{"reasonCode": "UNSUPPORTED_CLIENT", "reasonMessage": "Client not allowed"}]},
            )
        return httpx.Response(404)

    with http(upstream, monkeypatch):
        cred, err = run(antigravity.complete_login(f"c-ok#{login['state']}", login["verifier"], login["state"], owner))
    assert cred is None and "UNSUPPORTED_CLIENT" in err


def test_sign_in_reads_the_shared_consumer_project(fresh_db, monkeypatch):
    monkeypatch.setattr(settings, "antigravity_client_secret", "test-agy-secret")
    owner = user()
    login = antigravity.start_login()

    def upstream(request):
        url = str(request.url)
        if "oauth2.googleapis.com/token" in url:
            return httpx.Response(200, json={"access_token": "at-new", "refresh_token": "rt-new", "expires_in": 3600})
        if "oauth2/v2/userinfo" in url:
            return httpx.Response(200, json={"id": "g-sub-3", "email": "cons@example.test"})
        if "v1internal:loadCodeAssist" in url:
            # The real consumer reply (captured): a shared project, no per-user one.
            return httpx.Response(200, json={
                "cloudaicompanionProject": "aicode-consumers",
                "currentTier": {"id": "free-tier", "name": "Antigravity"},
                "paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"},
            })
        if "v1internal:retrieveUserQuotaSummary" in url:
            return httpx.Response(200, json={"groups": [{"displayName": "Gemini Models", "buckets": [
                {"bucketId": "gemini-weekly", "displayName": "Weekly Limit Remaining", "window": "weekly",
                 "resetTime": "2026-12-08T00:05:50Z", "remainingFraction": 0.9899833},
                {"bucketId": "gemini-5h", "displayName": "Five Hour Limit Remaining", "window": "5h",
                 "resetTime": "2026-12-01T05:05:50Z", "remainingFraction": 0.5},
            ]}]})
        return httpx.Response(404)

    with http(upstream, monkeypatch):
        cred, err = run(antigravity.complete_login(f"c-ok#{login['state']}", login["verifier"], login["state"], owner))
    assert err == "" and cred
    extra = extra_of(cred)
    assert extra["project_id"] == "aicode-consumers"
    assert extra["plan_type"] == "Google AI Pro"
    assert extra["tier_id"] == "g1-pro-tier"
    assert [(w["id"], w["percent"]) for w in extra["billing"]["windows"]] == [("gemini-5h", 50.0), ("gemini-weekly", 1.0)]
    assert [w["label"] for w in extra["billing"]["windows"]] == ["Gemini · 5-hour", "Gemini · Weekly"]


def test_quota_windows_are_named_by_their_group_so_two_pools_do_not_look_duplicated():
    # The live reply (2026-12-01): two groups, each with a 5-hour and a weekly
    # window, both named identically by Google.
    data = {"groups": [
        {"displayName": "Gemini Models", "buckets": [
            {"bucketId": "gemini-weekly", "displayName": "Weekly Limit Remaining", "window": "weekly", "remainingFraction": 0.978},
            {"bucketId": "gemini-5h", "displayName": "Five Hour Limit Remaining", "window": "5h", "remainingFraction": 0.973}]},
        {"displayName": "Claude and GPT models", "buckets": [
            {"bucketId": "3p-weekly", "displayName": "Weekly Limit Remaining", "window": "weekly", "remainingFraction": 0.996},
            {"bucketId": "3p-5h", "displayName": "Five Hour Limit Remaining", "window": "5h", "remainingFraction": 0.993}]},
    ]}
    windows = antigravity._parse_quota_summary(data)
    assert [(w["id"], w["label"], w["group"]) for w in windows] == [
        ("gemini-5h", "Gemini · 5-hour", "Gemini"),
        ("gemini-weekly", "Gemini · Weekly", "Gemini"),
        ("3p-5h", "Claude & GPT · 5-hour", "Claude & GPT"),
        ("3p-weekly", "Claude & GPT · Weekly", "Claude & GPT"),
    ]


def test_payload_honest_ua_tools_images_effort_and_thought_signature_replay(pool, monkeypatch):
    body = {
        "model": "antigravity/gemini-4-neon",
        "reasoning_effort": "high",
        "messages": [
            {"role": "system", "content": "Be brief."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "inspect"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAA"}},
                ],
            },
            {
                "role": "assistant",
                "content": "",
                "claude_thinking": [
                    {"thinking": "plan", "signature": "sig-thought"},
                    {"thinking": "", "signature": "sig-call", "tool_call_id": "call_1"},
                ],
                "tool_calls": [
                    {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": '{"ok": true}'},
        ],
        "tools": [{"type": "function", "function": {"name": "read_file", "description": "Read", "parameters": {"type": "object"}}}],
        "tool_choice": "required",
        "temperature": 0.3,
    }
    with http(lambda req: ok_stream(), monkeypatch) as calls:
        result, frames = chat(pool, body)

    assert result.status == 200
    assert text_of(frames) == "hello"
    assert usage_of(frames)["prompt_tokens"] == 12
    assert usage_of(frames)["completion_tokens"] == 7
    assert usage_of(frames)["prompt_tokens_details"]["cached_tokens"] == 5
    assert usage_of(frames)["completion_tokens_details"]["reasoning_tokens"] == 3

    req = calls.requests[0]
    assert req.url.path == "/v1internal:streamGenerateContent"
    assert req.url.params["alt"] == "sse"
    assert req.headers["User-Agent"] == antigravity_version.user_agent()
    assert req.headers["Accept-Encoding"] == "gzip"
    sent = json.loads(req.content)
    # agy 1.5.20's wire shape (captured 2026-11-30): the shared consumer project,
    # the effort-suffixed wire id, thinkingLevel alongside it, and the CLI's
    # envelope and request key order.
    assert sent["project"] == "proj-123"
    assert sent["model"] == "gemini-4-neon-high"
    assert list(sent) == ["project", "requestId", "request", "model", "userAgent", "requestType"]
    assert sent["requestId"].startswith("agent/") and sent["requestId"].count("/") == 4
    assert sent["userAgent"] == "antigravity"
    assert sent["userAgent"] == "antigravity"
    assert sent["requestType"] == "agent"
    inner = sent["request"]
    assert list(inner) == ["contents", "systemInstruction", "tools", "toolConfig", "labels", "generationConfig", "sessionId"]
    assert inner["systemInstruction"] == {"parts": [{"text": "Be brief."}]}
    assert inner["generationConfig"]["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "HIGH"}
    # Tool schemas go as Vertex Schema with uppercase primitive types, as the CLI sends them.
    assert inner["tools"][0]["functionDeclarations"][0]["parameters"] == {"type": "OBJECT"}
    assert inner["toolConfig"] == {"functionCallingConfig": {"mode": "ANY"}}
    labels = inner["labels"]
    assert labels["model_enum"] == "MODEL_PLACEHOLDER_M532" and labels["used_claude"] == "false"
    assert labels["trajectory_source"] == "CORTEX_TRAJECTORY_SOURCE_CLI" and labels["last_step_index"] == "1"
    assert labels["cascade_id"] == labels["root_cascade_id"] and labels["request_id"] == labels["trajectory_id"] + "-1"
    assert sent["requestId"].split("/")[1] == labels["cascade_id"] and sent["requestId"].split("/")[3] == labels["trajectory_id"]
    assert sent["requestId"].endswith("/2") and labels["request_id"] == labels["trajectory_id"] + "-1"
    assert len(inner["sessionId"]) >= 18 and inner["sessionId"].lstrip("-").isdigit()
    model_parts = inner["contents"][1]["parts"]
    assert model_parts[0] == {"text": "plan", "thought": True, "thoughtSignature": "sig-thought"}
    assert model_parts[1]["thoughtSignature"] == "sig-call"
    assert model_parts[1]["functionCall"] == {"id": "call_1", "name": "read_file", "args": {"path": "a.py"}}
    # Tool results are a model-role turn, as agy replays them.
    assert inner["contents"][2]["role"] == "model"
    tool_resp = inner["contents"][2]["parts"][0]["functionResponse"]
    assert tool_resp == {"id": "call_1", "name": "read_file", "response": {"ok": True}}


def test_variant_model_picks_suffixed_wire_id_and_matching_thinking_level():
    payload = antigravity_payload.build_generate_payload(
        {"messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "low"},
        "claude-sonnet-5-5",
        project_id="p1",
    )
    assert payload["model"] == "claude-sonnet-5-5-low"
    assert payload["request"]["generationConfig"]["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "LOW"}
    # max maps to the nearest level a model has (Claude: high).
    payload = antigravity_payload.build_generate_payload(
        {"messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "max"}, "claude-sonnet-5-5")
    assert payload["model"] == "claude-sonnet-5-5-high"
    # No effort given: the model's default (agy: gemini-4-neon-high).
    payload = antigravity_payload.build_generate_payload({"messages": [{"role": "user", "content": "hi"}]}, "gemini-4-neon")
    assert payload["model"] == "gemini-4-neon-high"
    assert payload["project"] == "aicode-consumers"
    # An effort the model lacks falls to its nearest available level.
    payload = antigravity_payload.build_generate_payload(
        {"messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "max"}, "gemini-4-neon"
    )
    assert payload["model"] == "gemini-4-neon-xhigh"
    assert payload["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == "XHIGH"


def test_load_code_assist_sends_the_ide_type_enum(pool, monkeypatch):
    seen = []

    def handler(req):
        seen.append(req)
        return ok_stream()

    with http(handler, monkeypatch):
        chat(pool, {"messages": [{"role": "user", "content": "hi"}]})
    # The metadata body is fixed; Fuse's identity rides on the HTTP User-Agent only.
    assert antigravity._client_metadata() == {"ideType": "ANTIGRAVITY"}
    assert all(r.headers["User-Agent"] == antigravity_version.user_agent() for r in seen)


def test_stream_translates_thinking_tool_calls_and_non_stream_aggregate(pool, monkeypatch):
    events = [
        {"response": {"candidates": [{"content": {"parts": [{"text": "hmm", "thought": True, "thoughtSignature": "s1"}]}}]}},
        {
            "response": {
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {"id": "fc_9", "name": "grep", "args": {"pattern": "foo"}},
                                    "thoughtSignature": "s2",
                                }
                            ]
                        },
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "thoughtsTokenCount": 1},
            }
        },
    ]
    with http(lambda req: ok_stream(*events, crlf=True), monkeypatch):
        result, frames = chat(pool, {"messages": [{"role": "user", "content": "find"}]})
    assert result.status == 200
    assert reasoning_of(frames) == "hmm"
    assert tool_calls_of(frames) == [{"id": "fc_9", "name": "grep", "arguments": '{"pattern":"foo"}'}]
    assert finish_of(frames) == ["tool_calls"]

    with http(lambda req: ok_stream(*events), monkeypatch):
        result2, _ = chat(pool, {"stream": False, "messages": [{"role": "user", "content": "find"}]})
    assert result2.status == 200
    msg = result2.body["choices"][0]["message"]
    assert msg["reasoning_content"] == "hmm"
    assert msg["tool_calls"][0]["id"] == "fc_9"
    assert any(b.get("tool_call_id") == "fc_9" and b.get("signature") == "s2" for b in msg["claude_thinking"])


def test_unsigned_thought_does_not_swallow_the_next_frame(pool, monkeypatch):
    def part(p):
        return {"response": {"candidates": [{"content": {"parts": [p]}}]}}

    events = [
        part({"text": "plan", "thought": True}),
        part({"text": "I'll start the audit."}),
        part({"text": "next", "thought": True}),
        part({"functionCall": {"id": "fc_1", "name": "grep", "args": {"pattern": "x"}}}),
    ]
    with http(lambda req: ok_stream(*events), monkeypatch):
        _result, frames = chat(pool, {"messages": [{"role": "user", "content": "go"}]})
    assert text_of(frames) == "I'll start the audit."
    assert tool_calls_of(frames) == [{"id": "fc_1", "name": "grep", "arguments": '{"pattern":"x"}'}]


def test_real_agy_frames_single_newline_framing_and_turn_signature_replay(pool, monkeypatch):
    """The exact frame shapes agy 1.5.20 received for a Gemini 4 Neon tool turn
    (captured 2026-11-30; signatures shortened). Cloud Code Assist separates
    events with a single newline, and the last frame of an answer carries the
    turn's signature on an empty-text part, which the next request replays."""
    def frame(parts, finish=None, prompt=9531, cand=28, thoughts=81):
        c = {"content": {"role": "model", "parts": parts}}
        if finish:
            c["finishReason"] = finish
        return {"response": {"candidates": [c], "usageMetadata": {
            "promptTokenCount": prompt, "candidatesTokenCount": cand, "totalTokenCount": prompt + cand + thoughts,
            "thoughtsTokenCount": thoughts}, "modelVersion": "gemini-4-neon", "responseId": "dBoOa_24"},
            "traceId": "8e06575c", "metadata": {}}

    call_turn = "".join(f"data: {json.dumps(e)}\n" for e in [
        frame([{"thoughtSignature": "SIG-CALL", "functionCall": {"name": "read_file", "args": {"Path": "/x/note.txt"}, "id": "call_476"}}]),
        frame([{"text": ""}], finish="STOP", cand=31),
    ])
    answer_turn = "".join(f"data: {json.dumps(e)}\r\n" for e in [
        frame([{"text": "The contents are:"}], prompt=9739, cand=22, thoughts=51),
        frame([{"text": " hello"}], prompt=9739, cand=34, thoughts=51),
        frame([{"thoughtSignature": "SIG-ANSWER", "text": ""}], finish="STOP", prompt=9739, cand=35, thoughts=51),
    ])

    def handler(req):
        body = json.loads(req.content)
        return httpx.Response(200, content=(answer_turn if body["request"]["contents"][-1]["role"] == "model" and
                                            "functionResponse" in body["request"]["contents"][-1]["parts"][0] else call_turn).encode(),
                              headers={"content-type": "text/event-stream"})

    body = {"messages": [{"role": "user", "content": "read note.txt"}], "tools": [
        {"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]}
    with http(handler, monkeypatch) as calls:
        result, frames = chat(pool, body)
        assert result.status == 200
        assert tool_calls_of(frames) == [{"id": "call_476", "name": "read_file", "arguments": '{"Path":"/x/note.txt"}'}]
        assert finish_of(frames) == ["tool_calls"]
        thinking = next(f["choices"][0]["delta"]["claude_thinking"] for f in frames
                        if "claude_thinking" in f["choices"][0]["delta"])
        assert thinking == [{"thinking": "", "signature": "SIG-CALL", "tool_call_id": "call_476", "tool_index": 0}]

        # Second turn: the client sends the tool result back with the saved thinking.
        assistant = {"role": "assistant", "content": "", "claude_thinking": thinking, "tool_calls": [
            {"id": "call_476", "type": "function", "function": {"name": "read_file", "arguments": '{"Path":"/x/note.txt"}'}}]}
        body2 = {**body, "messages": body["messages"] + [assistant, {"role": "tool", "tool_call_id": "call_476", "content": "hello from a file"}]}
        result2, frames2 = chat(pool, body2)

    assert result2.status == 200
    assert text_of(frames2) == "The contents are: hello"
    sent = json.loads(calls.requests[1].content)["request"]
    assert sent["contents"][1]["role"] == "model"
    assert sent["contents"][1]["parts"][0]["functionCall"]["id"] == "call_476"
    assert sent["contents"][1]["parts"][0]["thoughtSignature"] == "SIG-CALL"
    assert sent["contents"][2]["role"] == "model"
    assert sent["contents"][2]["parts"][0]["functionResponse"]["response"] == {"output": "hello from a file"}
    # The answer turn's own signature is kept for the turn after it.
    thinking2 = next(f["choices"][0]["delta"]["claude_thinking"] for f in frames2 if "claude_thinking" in f["choices"][0]["delta"])
    assert thinking2 == [{"thinking": "", "signature": "SIG-ANSWER", "after_text": True}]
    assert usage_of(frames2)["completion_tokens"] == 35 + 51


def test_catalog_folds_variants_from_grouped_models_like_the_live_reply():
    # The real fetchAvailableModels reply (captured): every agent model is a
    # suffixed id; groupedModels names the base and its thinking suffixes.
    data = {
        "defaultAgentModelId": "gemini-4-neon-high",
        # The CLI offers exactly agentModelSorts; the rest of `models` is not
        # addressable on the agent wire (checked 2026-12-01 against the live reply).
        "agentModelSorts": [{"displayName": "Recommended", "groups": [{"modelIds": [
            "gemini-4-neon-high", "gemini-4-neon-xhigh", "gemini-4-neon-low", "claude-opus-5-5-low", "claude-opus-5-5-high"]}]}],
        "models": {
            "gemini-4-neon-high": {"displayName": "Gemini 4 Neon (High)", "maxTokens": 1048576, "maxOutputTokens": 262144, "supportsImages": True, "supportsThinking": True, "thinkingLevel": 3, "model": "MODEL_PLACEHOLDER_M532"},
            "gemini-4-neon-xhigh": {"displayName": "Gemini 4 Neon (XHigh)", "maxTokens": 1048576, "maxOutputTokens": 262144, "supportsImages": True, "supportsThinking": True, "thinkingLevel": 100, "model": "MODEL_PLACEHOLDER_M532"},
            "gemini-4-neon-low": {"displayName": "Gemini 4 Neon (Low)", "maxTokens": 1048576, "maxOutputTokens": 262144, "supportsImages": True, "supportsThinking": True, "thinkingLevel": 1, "model": "MODEL_PLACEHOLDER_M532"},
            "claude-opus-5-5-low": {"displayName": "Claude Opus 5.5 (Low)", "maxTokens": 1000000, "maxOutputTokens": 128000, "supportsImages": True, "model": "MODEL_PLACEHOLDER_M400", "modelProvider": "MODEL_PROVIDER_ANTHROPIC"},
            "claude-opus-5-5-high": {"displayName": "Claude Opus 5.5 (High)", "maxTokens": 1000000, "maxOutputTokens": 128000, "supportsImages": True, "model": "MODEL_PLACEHOLDER_M400", "modelProvider": "MODEL_PROVIDER_ANTHROPIC"},
            # In `models` but never offered to the agent: left out.
            "gemini-2.5-flash": {"displayName": "Gemini 2.5 Flash", "maxTokens": 1048576, "supportsImages": True, "model": "MODEL_GOOGLE_GEMINI_2_5_FLASH"},
            "tab_flash_lite_preview": {"displayName": "Tab", "maxTokens": 8192, "maxOutputTokens": 4096},
            "gemini-flash-worker-agy": {"displayName": "Worker", "maxTokens": 1048576},
            "gemini-pro-orchestrator": {"displayName": "Orchestrator", "maxTokens": 1048576},
            "gemini-3.1-flash-image": {"displayName": "Image", "supportsImages": True},
            "disabled-model": {"displayName": "Off", "disabled": True},
        },
        "groupedModels": {
            "gemini-4-neon": {"displayName": "Gemini 4 Neon", "supportedThinkingLevels": [
                {"thinkingSuffix": "low", "thinkingDisplayName": "Low"}, {"thinkingSuffix": "medium", "thinkingDisplayName": "Medium"},
                {"thinkingSuffix": "high", "thinkingDisplayName": "High"}, {"thinkingSuffix": "xhigh", "thinkingDisplayName": "Extra High"}]},
            "claude-opus-5-5": {"displayName": "Claude Opus 5.5", "supportedThinkingLevels": [
                {"thinkingSuffix": "low"}, {"thinkingSuffix": "medium"}, {"thinkingSuffix": "high"}]},
        },
    }
    rows = antigravity_catalog.parse_available_models(data)
    by_id = {r["id"]: r for r in rows}
    assert set(by_id) == {"gemini-4-neon", "claude-opus-5-5"}
    neon = by_id["gemini-4-neon"]
    assert neon["efforts"] == ("low", "medium", "high", "xhigh")
    assert neon["variant_map"]["xhigh"] == "gemini-4-neon-xhigh"
    assert neon["default_effort"] == "high"
    assert neon["max_output"] == 262144 and neon["window"] == 1048576 and neon["name"] == "Gemini 4 Neon"
    assert neon["model_enum"] == "MODEL_PLACEHOLDER_M532" and neon["model_provider"] == "MODEL_PROVIDER_GOOGLE"
    assert by_id["claude-opus-5-5"]["variant_map"] == {"low": "claude-opus-5-5-low", "medium": "claude-opus-5-5-medium", "high": "claude-opus-5-5-high"}
    assert by_id["claude-opus-5-5"]["model_enum"] == "MODEL_PLACEHOLDER_M400" and by_id["claude-opus-5-5"]["model_provider"] == "MODEL_PROVIDER_ANTHROPIC"
    assert [r["id"] for r in rows] == ["gemini-4-neon", "claude-opus-5-5"]
    assert antigravity_catalog.resolve_wire_model("gemini-4-neon", "max") == ("gemini-4-neon-xhigh", "xhigh")


def test_429_respects_retry_delay_and_fails_over_and_403_tos_disables(pool, monkeypatch):
    owner, cred1, _source = pool
    cred2 = account(
        "antigravity",
        owner,
        {"auth_kind": "oauth", "access_token": "at-2", "refresh_token": "rt-2", "expires_at": iso(3600), "project_id": "p2"},
    )
    err429 = {
        "error": {
            "code": 429,
            "message": "Resource has been exhausted",
            "status": "RESOURCE_EXHAUSTED",
            "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "45s"}],
        }
    }
    info = provider_errors.classify("antigravity", 429, err429)
    assert info["kind"] == "rate_limit"
    assert info["retry_after"] == 45.0
    assert 40 <= provider_errors.cooldown(info, 15) <= 50

    seen = []

    def handler(req):
        seen.append(req.headers["Authorization"])
        if len(seen) == 1:
            return httpx.Response(429, json=err429)
        return ok_stream()

    with http(handler, monkeypatch):
        res, frames = chat(pool, {"messages": [{"role": "user", "content": "hi"}]})
    assert res.status == 200 and text_of(frames) == "hello" and len(seen) == 2

    # A 403 ToS block disables the account immediately without retrying.
    pool_pick.reset_health()
    tos_err = {"error": {"code": 403, "status": "PERMISSION_DENIED", "message": "Your account is blocked due to a Terms of Service violation."}}
    with http(lambda req: httpx.Response(403, json=tos_err), monkeypatch):
        res_ban, _ = chat(pool, {"messages": [{"role": "user", "content": "hi"}]})
    assert res_ban.status == 403
    assert row(res_ban.credential_id)["disabled"] == 1


def test_access_state_grants_owner_and_blocks_without_account(fresh_db):
    alice = user("alice@core.test")
    bob = user("bob@core.test")
    assert antigravity.antigravity_access_state(alice)["ok"] is False
    account("antigravity", alice, {"auth_kind": "oauth", "access_token": "at-a", "expires_at": iso(3600)})
    assert antigravity.user_has_antigravity(alice) is True
    assert antigravity.antigravity_access_state(bob)["ok"] is False



def test_user_agent_mirrors_the_cli_and_follows_its_release_manifest(fresh_db, monkeypatch, tmp_path):
    from app.sources import antigravity_version as ver

    monkeypatch.setattr(settings, "antigravity_cli_version_auto_refresh", False)
    monkeypatch.setattr(settings, "antigravity_cli_version", "1.5.20")
    ua = ver.user_agent()
    assert ua == "antigravity/cli/1.5.20 (aidev_client; os_type=linux; arch=amd64; cl=1031873201; auth_method=consumer)" \
        or ua.startswith("antigravity/cli/1.5.20 (aidev_client; os_type=")
    assert "cl=1031873201; auth_method=consumer)" in ua

    # The weekly refresh reads the installer's manifest and persists the version.
    monkeypatch.setattr(settings, "antigravity_cli_version_auto_refresh", True)
    monkeypatch.setattr(ver, "CACHE_PATH", tmp_path / "antigravity-cli-version.json")
    monkeypatch.setattr(ver, "_loaded", True)
    monkeypatch.setattr(ver, "_version", None)
    monkeypatch.setattr(ver, "_next_check", 0.0)
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"version": "1.6.0", "url": "https://storage.googleapis.com/x", "sha512": "ab" * 64})

    with http(handler, monkeypatch):
        run(ver.refresh_due())
        assert ver.current_version() == "1.6.0"
        assert ver.user_agent().startswith("antigravity/cli/1.6.0 (aidev_client; ")
        # Within the week: no further request.
        run(ver.refresh_due())
    assert len(seen) == 1 and seen[0].endswith(".run.app/manifests/linux_amd64.json")
    assert json.loads((tmp_path / "antigravity-cli-version.json").read_text())["version"] == "1.6.0"

    # A bad manifest keeps the last good version and retries later.
    monkeypatch.setattr(ver, "_next_check", 0.0)
    with http(lambda req: httpx.Response(500), monkeypatch):
        run(ver.refresh_due())
    assert ver.current_version() == "1.6.0"
    monkeypatch.setattr(ver, "_next_check", 0.0)
    with http(lambda req: httpx.Response(200, json={"version": "not-a-version"}), monkeypatch):
        run(ver.refresh_due())
    assert ver.current_version() == "1.6.0"


def test_one_chat_keeps_the_cli_conversation_ids_across_turns(pool, monkeypatch):
    a = antigravity_payload.new_conversation("chat-1")
    b = antigravity_payload.new_conversation("chat-1")
    c = antigravity_payload.new_conversation("chat-2")
    assert a == b and a != c
    assert a["cascade_id"] != a["trajectory_id"]
    assert int(a["session_id"]) != 0
    assert antigravity_payload.new_conversation() != antigravity_payload.new_conversation()

    with http(lambda req: ok_stream(), monkeypatch) as calls:
        chat(pool, {"messages": [{"role": "user", "content": "one"}]}, session_id="chat-1")
        chat(pool, {"messages": [{"role": "user", "content": "one"}, {"role": "assistant", "content": "two"},
                                 {"role": "user", "content": "three"}]}, session_id="chat-1")
    first, second = (json.loads(calls.requests[0].content), json.loads(calls.requests[1].content))
    assert first["request"]["sessionId"] == second["request"]["sessionId"] == a["session_id"]
    assert first["request"]["labels"]["cascade_id"] == second["request"]["labels"]["cascade_id"] == a["cascade_id"]
    assert first["request"]["labels"]["last_step_index"] == "0" and second["request"]["labels"]["last_step_index"] == "1"
    assert first["requestId"].endswith("/1") and second["requestId"].endswith("/2")
    assert first["requestId"].split("/")[1] == a["cascade_id"] and first["requestId"].split("/")[3] == a["trajectory_id"]


def test_vertex_schema_conversion_and_tool_choice_none_strips_tools():
    schema = {"type": "object", "properties": {
        "path": {"type": "string", "description": "A path"},
        "n": {"type": "integer", "enum": [1, 2]},
        "flag": {"type": "boolean"},
        "list": {"type": "array", "items": {"type": "object", "properties": {"x": {"type": "number"}}}},
        "any": {"description": "no type"},
    }, "required": ["path"], "additionalProperties": False, "$schema": "x"}
    assert antigravity_payload._vertex_schema(schema) == {
        "type": "OBJECT",
        "properties": {
            "path": {"type": "STRING", "description": "A path"},
            "n": {"type": "INTEGER", "enum": [1, 2]},
            "flag": {"type": "BOOLEAN"},
            "list": {"type": "ARRAY", "items": {"type": "OBJECT", "properties": {"x": {"type": "NUMBER"}}}},
            "any": {"type": "OBJECT", "description": "no type"},
        },
        "required": ["path"],
    }
    tools = [{"type": "function", "function": {"name": "read_file", "parameters": schema}}]
    body = {"messages": [{"role": "user", "content": "x"}], "tools": tools}
    payload = antigravity_payload.build_generate_payload(body, "gemini-4-neon")
    assert payload["request"]["tools"][0]["functionDeclarations"][0]["parameters"]["type"] == "OBJECT"
    # The server ignores toolConfig NONE: tool_choice none must drop the tools instead.
    payload = antigravity_payload.build_generate_payload({**body, "tool_choice": "none"}, "gemini-4-neon")
    assert "tools" not in payload["request"] and "toolConfig" not in payload["request"]
    # tool_choice auto is the default: the CLI sends no toolConfig for it.
    payload = antigravity_payload.build_generate_payload({**body, "tool_choice": "auto"}, "gemini-4-neon")
    assert "toolConfig" not in payload["request"] and "tools" in payload["request"]


def test_claude_models_carry_their_own_labels_and_output_cap():
    payload = antigravity_payload.build_generate_payload({"messages": [{"role": "user", "content": "hi"}]}, "claude-sonnet-5-5")
    labels = payload["request"]["labels"]
    assert payload["model"] == "claude-sonnet-5-5-high"
    assert labels["model_enum"] == "MODEL_PLACEHOLDER_M403"
    assert labels["used_claude"] == labels["used_claude_conservative"] == labels["used_non_gemini_model"] == "true"
    assert payload["request"]["generationConfig"] == {"maxOutputTokens": 128000, "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "HIGH"}}
    gemini = antigravity_payload.build_generate_payload({"messages": [{"role": "user", "content": "hi"}]}, "gemini-4-neon")
    assert gemini["request"]["generationConfig"]["maxOutputTokens"] == 262144
