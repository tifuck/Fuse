"""Antigravity subscription pool: OAuth PKCE paste sign-in, honest identification,
Cloud Code Assist payload/SSE translation (tools, images, thoughtSignature
replay, effort/variant mapping), catalog parsing, quota refresh, and errors."""
import asyncio
import json
import time
from collections import Counter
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


def wire(request) -> list[str]:
    """The header names of a sent request, in wire order."""
    return [key.decode() for key, _ in request.headers.raw]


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
    with patch.object(antigravity, "refresh_due", new_callable=AsyncMock),             patch.object(antigravity, "_session_start", new=AsyncMock(return_value=False)), \
            patch.object(antigravity, "_title_request", new_callable=AsyncMock), \
            patch.object(antigravity, "refresh_quota", new_callable=AsyncMock):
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
    monkeypatch.setattr(settings, "antigravity_cli_version_auto_refresh", False)
    monkeypatch.setattr(settings, "antigravity_cli_version", "1.5.20")
    owner = user()
    login = antigravity.start_login()
    assert "accounts.google.com/o/oauth2/auth" in login["auth_url"]
    assert "antigravity.google%2Foauth-callback" in login["auth_url"]

    def upstream(request):
        url = str(request.url)
        if "oauth2.googleapis.com/token" in url:
            # The CLI's Go oauth2 client: Go's own User-Agent, sorted form fields, nothing else.
            assert wire(request) == ["Host", "User-Agent", "Content-Length", "Content-Type", "Accept-Encoding"]
            assert request.headers["User-Agent"] == "Go-http-client/1.1"
            assert request.headers["Content-Type"] == "application/x-www-form-urlencoded"
            assert [part.split("=")[0] for part in request.content.decode().split("&")] == [
                "client_id", "client_secret", "code", "code_verifier", "grant_type", "redirect_uri"]
            return httpx.Response(200, json={"access_token": "at-new", "refresh_token": "rt-new", "expires_in": 3600})
        if "oauth2/v2/userinfo" in url:
            assert wire(request) == ["Host", "User-Agent", "Authorization", "Accept-Encoding"]
            assert request.headers["User-Agent"] == "Go-http-client/1.1"
            return httpx.Response(200, json={"id": "g-sub-1", "email": "dev@example.test"})
        if "v1internal:loadCodeAssist" in url:
            assert json.loads(request.content) == {"metadata": {"ideType": "ANTIGRAVITY"}}
            # Cloud Code Assist serves this OAuth client only to the official CLI's User-Agent,
            # with the build id of that release, and in Go's header order.
            assert request.headers["User-Agent"] == antigravity_version.user_agent()
            assert request.headers["User-Agent"].startswith("antigravity/cli/1.5.20 (aidev_client; ")
            assert "cl=1031873201; auth_method=consumer)" in request.headers["User-Agent"]
            assert wire(request) == ["Host", "User-Agent", "Content-Length", "Authorization", "Content-Type", "Accept-Encoding"]
            assert request.headers["Accept-Encoding"] == "gzip"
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
    # The CLI starts right after its sign-in: its start reads name the project.
    startup = [r for r in calls.requests if any(p in str(r.url) for p in ("fetchUserInfo", "fetchAdminControls", "listExperiments"))]
    assert sorted({r.url.path for r in startup}) == [
        "/v1internal:fetchAdminControls", "/v1internal:fetchUserInfo", "/v1internal:listExperiments"]
    assert all(json.loads(r.content) == {"project": "proj-abc"} for r in startup)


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
    assert [w["label"] for w in extra["billing"]["windows"]] == ["Gemini 5-hour", "Gemini Weekly"]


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
        ("gemini-5h", "Gemini 5-hour", "Gemini"),
        ("gemini-weekly", "Gemini Weekly", "Gemini"),
        ("3p-5h", "Claude & GPT 5-hour", "Claude & GPT"),
        ("3p-weekly", "Claude & GPT Weekly", "Claude & GPT"),
    ]


def _call_name(request) -> str:
    host = request.url.host
    if host == "www.googleapis.com":
        return "userinfo"
    if host == "lh3.googleusercontent.com":
        return "avatar"
    if host == "aicode.googleapis.com":
        return "fetchConfig"
    if host == "www.gstatic.com":
        return "marketplace"
    if "cascadeNuxes" in request.url.path:
        return "cascadeNuxes"
    return request.url.path.split(":")[-1]


def test_session_start_sends_the_cli_start_once_phase_by_phase(fresh_db, monkeypatch):
    owner = user()
    cred = account("antigravity", owner, {"auth_kind": "oauth", "access_token": "at-1", "expires_at": iso(3600),
                                          "project_id": "aicode-consumers"})

    def upstream(request):
        name = _call_name(request)
        if name == "userinfo":
            return httpx.Response(200, json={"id": "g-1", "picture": "https://lh3.googleusercontent.com/a/pic=s96-c"})
        if name == "avatar":
            return httpx.Response(200, content=b"\x89PNG", headers={"content-type": "image/png"})
        if name == "retrieveUserQuotaSummary":
            return httpx.Response(200, json={"buckets": [{"bucketId": "b-5h", "window": "5h", "remainingFraction": 0.6}]})
        return httpx.Response(200, json={})

    async def go():
        return (await antigravity._session_start(cred, "at-1", "aicode-consumers"),
                await antigravity._session_start(cred, "at-1", "aicode-consumers"))

    with http(upstream, monkeypatch) as calls:
        assert run(go()) == (True, False)
    # agy 1.5.21's start (captured): userinfo (then its avatar) beside loadCodeAssist
    # first, loadCodeAssist with a quota read last, and an open session sends no second start.
    names = [_call_name(r) for r in calls.requests]
    assert set(names[:3]) == {"userinfo", "avatar", "loadCodeAssist"}
    assert set(names[-5:-3]) == {"loadCodeAssist", "retrieveUserQuotaSummary"}
    assert sorted(names[-3:]) == ["cascadeNuxes", "marketplace", "marketplace"]
    assert Counter(names) == Counter({
        "userinfo": 2, "avatar": 2, "loadCodeAssist": 3, "retrieveUserQuotaSummary": 3, "fetchAdminControls": 1,
        "fetchUserInfo": 2, "fetchAvailableModels": 1, "listExperiments": 1, "fetchConfig": 2, "cascadeNuxes": 1,
        "marketplace": 2})
    market = next(r for r in calls.requests if _call_name(r) == "marketplace")
    assert wire(market) == ["Host", "User-Agent", "Cache-Control", "Accept-Encoding"]
    assert "auth_method" not in market.headers["User-Agent"] and market.headers["User-Agent"].startswith("antigravity/cli/")
    scoped = [r for r in calls.requests
              if _call_name(r) not in ("userinfo", "avatar", "fetchConfig", "loadCodeAssist", "marketplace", "cascadeNuxes")]
    assert all(json.loads(r.content) == {"project": "aicode-consumers"} for r in scoped)
    config = next(r for r in calls.requests if _call_name(r) == "fetchConfig")
    assert config.method == "GET" and wire(config) == ["Host", "User-Agent", "Authorization", "Accept-Encoding"]
    assert config.headers["User-Agent"] == antigravity_version.user_agent()
    avatar = next(r for r in calls.requests if _call_name(r) == "avatar")
    assert wire(avatar) == ["Host", "User-Agent", "Accept-Encoding"] and avatar.headers["User-Agent"] == "Go-http-client/1.1"
    assert extra_of(cred)["billing"]["windows"][0]["percent"] == 40.0


def test_ticker_polls_config_refreshes_models_and_quits_once_idle(fresh_db, monkeypatch):
    owner = user()
    cred = account("antigravity", owner, {"auth_kind": "oauth", "access_token": "at-1", "expires_at": iso(3600),
                                          "project_id": "proj-123"})
    monkeypatch.setattr(antigravity, "TICK", 0)
    monkeypatch.setattr(antigravity, "HEARTBEAT_TICKS", 2)
    antigravity._sessions[cred] = time.monotonic()
    ticks = []

    def upstream(request):
        if "fetchAvailableModels" in request.url.path:
            antigravity._sessions[cred] = float("-inf")  # idle from here on: the next tick quits
        if "fetchConfig" in request.url.path:
            ticks.append(request)
        return httpx.Response(200, json={})

    with http(upstream, monkeypatch) as calls:
        run(antigravity._heartbeat(cred))
    # Tick 1: fetchConfig; tick 2: fetchConfig with the model refresh; tick 3: quit.
    assert [_call_name(r) for r in calls.requests] == [
        "fetchConfig", "fetchConfig", "fetchAvailableModels", "loadCodeAssist", "fetchUserInfo"]
    assert calls.json_bodies("fetchAvailableModels") == [{"project": "proj-123"}]
    assert calls.json_bodies("fetchUserInfo") == [{"project": "proj-123"}]
    assert all(r.method == "GET" for r in ticks)


def test_first_model_request_of_a_conversation_goes_with_agys_title_request(pool, monkeypatch):
    owner, _cred, source = pool
    first = {"messages": [{"role": "user", "content": "Fix the login bug"}]}
    later = {"messages": [{"role": "user", "content": "Fix the login bug"}, {"role": "assistant", "content": "Done."},
                          {"role": "user", "content": "Thanks"}]}
    with patch.object(antigravity, "_title_request", new_callable=AsyncMock) as title:
        with http(lambda req: ok_stream(), monkeypatch) as calls:
            result, _ = chat(pool, first, session_id="s-title")
            chat(pool, later, session_id="s-title")
    assert result.status == 200 and title.await_count == 1
    token, payload = title.await_args.args
    main = calls.json_bodies("streamGenerateContent")[0]
    assert token == "at-1" and list(payload) == ["project", "requestId", "request", "model", "userAgent", "requestType"]
    assert (payload["model"], payload["requestType"], payload["userAgent"]) == ("gemini-3.5-flash-lite", "checkpoint", "antigravity")
    assert payload["requestId"].startswith("checkpoint/") and payload["project"] == main["project"]
    assert list(payload["request"]) == ["contents", "systemInstruction", "generationConfig", "sessionId"]
    assert payload["request"]["contents"] == [{"role": "user", "parts": [{"text": "Fix the login bug"}]}]
    assert payload["request"]["sessionId"] == main["request"]["sessionId"]
    assert payload["request"]["generationConfig"] == {"thinkingConfig": {"includeThoughts": True, "thinkingLevel": "LOW"}}
    assert payload["request"]["systemInstruction"]["parts"][0]["text"].startswith("You are a conversation title generator.")


def test_quota_is_reread_after_a_turn_ends_not_after_a_tool_step(pool, monkeypatch):
    owner, cred, source = pool
    tool_step = {"response": {"candidates": [{"content": {"role": "model", "parts": [
        {"functionCall": {"id": "fc_1", "name": "grep", "args": {"pattern": "x"}}}]}, "finishReason": "STOP"}]}}

    async def go():
        result = await source.chat({"model": "antigravity/gemini-4-neon", "stream": True,
                                    "messages": [{"role": "user", "content": "hi"}]}, user_id=owner)
        await drain(result)
        await asyncio.gather(*antigravity._background)

    with patch.object(antigravity, "refresh_quota", new_callable=AsyncMock) as quota:
        with http(lambda req: ok_stream(tool_step), monkeypatch):
            run(go())
        assert quota.await_count == 0
        with http(lambda req: ok_stream(), monkeypatch):
            run(go())
    assert quota.await_count == 1 and quota.await_args.kwargs == {"force": False}
    assert quota.await_args.args[0]["id"] == cred


def test_idle_quota_is_reread_only_when_spent_or_past_its_reset(fresh_db):
    owner = user()
    old = iso(-antigravity.STALE_QUOTA_TTL - 60)

    def linked(checked_at, percent, resets_at):
        return account("antigravity", owner, {"auth_kind": "oauth", "access_token": "at-1", "billing": {
            "checked_at": checked_at, "windows": [{"id": "w", "percent": percent, "resets_at": resets_at}]}})

    spent, reset, fresh_spent, live = (linked(old, 100.0, iso(2 * 86400)), linked(old, 40.0, iso(-60)),
                                       linked(iso(0), 100.0, iso(2 * 86400)), linked(old, 40.0, iso(3600)))
    with patch.object(antigravity, "refresh_quota", new_callable=AsyncMock) as quota:
        run(antigravity.refresh_stale_quotas())
    assert sorted(c.args[0]["id"] for c in quota.await_args_list) == sorted([spent, reset])
    assert fresh_spent and live


def test_quota_buckets_that_count_what_is_left():
    windows = antigravity._parse_quota_summary({"buckets": [
        {"bucketId": "credits", "displayName": "Credits", "remainingAmount": "12"},
        {"bucketId": "spent", "displayName": "Spent", "remainingAmount": "0"},
        {"bucketId": "b-5h", "window": "5h", "remainingFraction": 0.5},
    ]})
    assert [(w["id"], w["percent"], w.get("remaining")) for w in windows] == [
        ("spent", 100.0, 0), ("b-5h", 50.0, None), ("credits", None, 12)]


def test_catalog_is_read_upstream_only_before_cli_traffic_filled_it(fresh_db, monkeypatch):
    antigravity_catalog._remember_models([{"id": "gemini-4-neon"}])
    with http(lambda req: httpx.Response(500), monkeypatch) as calls:
        assert run(antigravity.fetch_catalog()) == [antigravity_catalog.fuse_id("gemini-4-neon")]
    assert calls.requests == []


def test_an_idle_pool_reads_the_catalog_again_once_no_heartbeat_kept_it_fresh(pool, monkeypatch):
    # Without its own read an idle pool listed its first catalog until a restart.
    antigravity_catalog._remember_models([{"id": "gemini-4-neon"}])
    monkeypatch.setattr(antigravity_catalog, "_models_cache",
                        (time.time() - antigravity.CATALOG_FRESH - 1, antigravity_catalog._models_cache[1]))
    live = {"models": {"gemini-4-neon": {}, "gemini-helium": {}},
            "agentModelSorts": [{"groups": [{"modelIds": ["gemini-4-neon", "gemini-helium"]}]}]}
    with http(lambda req: httpx.Response(200, json=live), monkeypatch):
        assert antigravity_catalog.fuse_id("gemini-helium") in run(antigravity.fetch_catalog())


@pytest.mark.parametrize("part", [
    {"type": "file", "file": {"file_data": "YWJj"}},
    {"type": "input_file", "file_id": "f1"},
    {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
    {"type": "input_image", "image_url": "http://example.test/b.jpg"},
])
def test_antigravity_refuses_unsupported_attachments_before_posting_the_text(pool, monkeypatch, part):
    body = {"messages": [{"role": "user", "content": [{"type": "text", "text": "inspect"}, part]}]}
    with http([], monkeypatch) as calls:
        result, _ = chat(pool, body)
    assert result.status == 400 and result.body["error"]["message"]
    assert not calls.requests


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

    req = next(r for r in calls.requests if "streamGenerateContent" in r.url.path)
    assert req.url.path == "/v1internal:streamGenerateContent"
    assert req.url.params["alt"] == "sse"
    assert req.headers["User-Agent"] == antigravity_version.user_agent()
    assert req.headers["Accept-Encoding"] == "gzip"
    # Go's net/http wire order, and none of httpx's own default headers.
    assert wire(req) == ["Host", "User-Agent", "Content-Length", "Authorization", "Content-Type", "Accept-Encoding"]
    assert req.headers["Host"] and req.headers["Content-Length"] == str(len(req.content))
    # The CLI posts the trajectory's ACLs before a conversation's first stream.
    acl = next(r for r in calls.requests if "writeTrajectoryAcls" in r.url.path)
    assert calls.requests.index(acl) < calls.requests.index(req)
    assert wire(acl) == wire(req)
    sent = json.loads(req.content)
    # agy 1.5.21's wire shape (captured 2026-12-01): the shared consumer project,
    # the effort-suffixed wire id, thinkingLevel alongside it, and the CLI's
    # envelope and request key order.
    assert sent["project"] == "proj-123"
    assert sent["model"] == "gemini-4-neon-high"
    assert list(sent) == ["project", "requestId", "request", "model", "userAgent", "requestType"]
    assert sent["requestId"].startswith("agent/") and sent["requestId"].count("/") == 4
    assert sent["userAgent"] == "antigravity"
    assert sent["requestType"] == "agent"
    inner = sent["request"]
    assert list(inner) == ["contents", "systemInstruction", "tools", "toolConfig", "labels", "generationConfig", "sessionId"]
    # The CLI's systemInstruction is a user-role content.
    assert inner["systemInstruction"] == {"role": "user", "parts": [{"text": "Be brief."}]}
    assert inner["generationConfig"]["thinkingConfig"] == {"includeThoughts": True, "thinkingLevel": "HIGH"}
    # Tool schemas go as Vertex Schema with uppercase primitive types, as the CLI sends them.
    assert inner["tools"][0]["functionDeclarations"][0]["parameters"] == {"type": "OBJECT"}
    assert inner["toolConfig"] == {"functionCallingConfig": {"mode": "ANY"}}
    labels = inner["labels"]
    assert labels["model_enum"] == "MODEL_PLACEHOLDER_M532" and labels["used_claude"] == "false"
    assert labels["trajectory_source"] == "CORTEX_TRAJECTORY_SOURCE_CLI"
    # Every user message, answer and tool step is one trajectory step: the
    # request after a tool result continues at step 2 and its requestId ends /3.
    assert labels["last_step_index"] == "2"
    assert labels["cascade_id"] == labels["root_cascade_id"] and labels["request_id"] == labels["trajectory_id"] + "-1"
    assert json.loads(acl.content) == {"trajectoryId": labels["trajectory_id"]}
    assert "last_execution_id" not in labels
    assert sent["requestId"].split("/")[1] == labels["cascade_id"] and sent["requestId"].split("/")[3] == labels["trajectory_id"]
    assert sent["requestId"].endswith("/3")
    assert len(inner["sessionId"]) >= 18 and inner["sessionId"].lstrip("-").isdigit()
    model_parts = inner["contents"][1]["parts"]
    assert model_parts[0] == {"text": "plan", "thought": True, "thoughtSignature": "sig-thought"}
    assert model_parts[1]["thoughtSignature"] == "sig-call"
    assert model_parts[1]["functionCall"] == {"id": "call_1", "name": "read_file", "args": {"path": "a.py"}}
    # Tool results are a model-role turn, as agy replays them: id, name and
    # the output-wrapped text, whatever that text is.
    assert inner["contents"][2]["role"] == "model"
    tool_resp = inner["contents"][2]["parts"][0]["functionResponse"]
    assert tool_resp == {"id": "call_1", "name": "read_file", "response": {"output": '{"ok": true}'}}
    assert list(tool_resp) == ["id", "name", "response"]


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
    # The CLI sends xhigh as its numeric enum value; every other level by name.
    assert payload["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"] == 100
    assert payload["request"]["labels"]["model_enum"] == "MODEL_PLACEHOLDER_M535"
    # Each effort variant carries its own enum.
    low = antigravity_payload.build_generate_payload(
        {"messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "low"}, "gemini-4-neon"
    )
    assert low["request"]["labels"]["model_enum"] == "MODEL_PLACEHOLDER_M534"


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
        if "writeTrajectoryAcls" in str(req.url):
            return httpx.Response(200, json={})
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
        # The answer turn's own signature is kept for the turn after it.
        thinking2 = next(f["choices"][0]["delta"]["claude_thinking"] for f in frames2 if "claude_thinking" in f["choices"][0]["delta"])

        # A third user turn: the answer's signature rides on the answer text part,
        # the trajectory continues after that answer and the new message (step 2,
        # requestId /3), and the labels name the previous turn's execution.
        answer = {"role": "assistant", "content": "The contents are: hello", "claude_thinking": thinking2}
        body3 = {**body, "messages": body2["messages"] + [answer, {"role": "user", "content": "thanks"}]}
        result3, _frames3 = chat(pool, body3)

    assert result2.status == 200 and result3.status == 200
    assert text_of(frames2) == "The contents are: hello"
    sent = calls.json_bodies("streamGenerateContent")[1]["request"]
    assert sent["contents"][1]["role"] == "model"
    assert sent["contents"][1]["parts"][0]["functionCall"]["id"] == "call_476"
    assert sent["contents"][1]["parts"][0]["thoughtSignature"] == "SIG-CALL"
    assert sent["contents"][2]["role"] == "model"
    assert sent["contents"][2]["parts"][0]["functionResponse"] == {
        "id": "call_476", "name": "read_file", "response": {"output": "hello from a file"}}
    # The answer turn's own signature is kept for the turn after it.
    assert thinking2 == [{"thinking": "", "signature": "SIG-ANSWER", "after_text": True}]
    assert usage_of(frames2)["completion_tokens"] == 35 + 51
    sent3 = calls.json_bodies("streamGenerateContent")[2]
    assert sent3["request"]["contents"][-2] == {"role": "model", "parts": [{"text": "The contents are: hello", "thoughtSignature": "SIG-ANSWER"}]}
    assert sent3["request"]["contents"][-1]["role"] == "user"
    labels3 = sent3["request"]["labels"]
    assert list(labels3)[:3] == ["cascade_id", "last_execution_id", "last_step_index"]
    # user, tool call, tool result, answer, user: the request is step 5 of the trajectory.
    assert labels3["last_step_index"] == "4" and labels3["request_id"].endswith("-2") and sent3["requestId"].endswith("/5")
    # Without a session each request is its own conversation, each preceded by its ACL post.
    assert [r.url.path for r in calls.requests].count("/v1internal:writeTrajectoryAcls") == 3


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
            "gemini-4-neon-xhigh": {"displayName": "Gemini 4 Neon (XHigh)", "maxTokens": 1048576, "maxOutputTokens": 262144, "supportsImages": True, "supportsThinking": True, "thinkingLevel": 100, "model": "MODEL_PLACEHOLDER_M535"},
            "gemini-4-neon-low": {"displayName": "Gemini 4 Neon (Low)", "maxTokens": 1048576, "maxOutputTokens": 262144, "supportsImages": True, "supportsThinking": True, "thinkingLevel": 1, "model": "MODEL_PLACEHOLDER_M534"},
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
    # Each effort variant carries its own enum, which the CLI sends as labels.model_enum.
    assert neon["variant_enum"] == {"gemini-4-neon-low": "MODEL_PLACEHOLDER_M534", "gemini-4-neon-high": "MODEL_PLACEHOLDER_M532",
                                    "gemini-4-neon-xhigh": "MODEL_PLACEHOLDER_M535"}
    assert by_id["claude-opus-5-5"]["variant_enum"] == {"claude-opus-5-5-low": "MODEL_PLACEHOLDER_M400", "claude-opus-5-5-high": "MODEL_PLACEHOLDER_M400"}
    antigravity_catalog._remember_models(rows)
    low = antigravity_payload.build_generate_payload(
        {"messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "low"}, "gemini-4-neon"
    )
    assert low["request"]["labels"]["model_enum"] == "MODEL_PLACEHOLDER_M534"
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
        if "streamGenerateContent" not in str(req.url):
            return ok_stream()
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


def test_token_refresh_and_catalog_carry_the_cli_identity(pool, monkeypatch):
    owner, _cred, _source = pool
    stale = account("antigravity", owner, {"auth_kind": "oauth", "access_token": "at-old", "refresh_token": "rt-old",
                                         "expires_at": iso(-60), "project_id": ""})

    def handler(req):
        url = str(req.url)
        if "oauth2.googleapis.com/token" in url:
            # The CLI's Go oauth2 client: Go's User-Agent, fields in sorted order.
            assert wire(req) == ["Host", "User-Agent", "Content-Length", "Content-Type", "Accept-Encoding"]
            assert req.headers["User-Agent"] == "Go-http-client/1.1"
            assert [part.split("=")[0] for part in req.content.decode().split("&")] == [
                "client_id", "client_secret", "grant_type", "refresh_token"]
            return httpx.Response(200, json={"access_token": "at-new", "refresh_token": "rt-new", "expires_in": 3600})
        if "fetchAvailableModels" in url:
            assert wire(req) == ["Host", "User-Agent", "Content-Length", "Authorization", "Content-Type", "Accept-Encoding"]
            assert req.headers["User-Agent"] == antigravity_version.user_agent()
            # The CLI's fetchAvailableModels always names the project.
            assert json.loads(req.content)["project"]
            return httpx.Response(200, json={"models": {}})
        return httpx.Response(404)

    with http(handler, monkeypatch) as calls:
        assert run(antigravity.refresh_one(row(stale)))
        assert run(antigravity.fetch_catalog()) == list(antigravity_catalog.ANTIGRAVITY_MODELS)
    assert extra_of(stale)["refresh_token"] == "rt-new" and extra_of(stale)["access_token"] == "at-new"
    catalog = calls.json_bodies("fetchAvailableModels")
    assert catalog[0] == {"project": "proj-123"} and catalog[-1] == {"project": "aicode-consumers"}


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
    with http(lambda req: httpx.Response(200, json=[{"version": "1.6.1"}]), monkeypatch):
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
    first, second = calls.json_bodies("streamGenerateContent")
    assert first["request"]["sessionId"] == second["request"]["sessionId"] == a["session_id"]
    assert first["request"]["labels"]["cascade_id"] == second["request"]["labels"]["cascade_id"] == a["cascade_id"]
    assert first["request"]["labels"]["trajectory_id"] == second["request"]["labels"]["trajectory_id"] == a["trajectory_id"]
    # The second user turn continues the trajectory after the answer and the
    # message (agy 1.5.21: step 2, requestId /3) and names the first turn's execution.
    assert first["request"]["labels"]["last_step_index"] == "0" and second["request"]["labels"]["last_step_index"] == "2"
    assert first["requestId"].endswith("/1") and second["requestId"].endswith("/3")
    execution = antigravity_payload.new_conversation("chat-1", turn=0)["execution_id"]
    assert second["request"]["labels"]["last_execution_id"] == execution
    assert antigravity_payload.new_conversation("chat-1", turn=1)["execution_id"] != execution
    assert antigravity_payload.new_conversation("chat-2", turn=0)["execution_id"] != execution
    assert first["requestId"].split("/")[1] == a["cascade_id"] and first["requestId"].split("/")[3] == a["trajectory_id"]
    # The CLI posts a trajectory's ACLs once per conversation, before its first stream.
    assert [r.url.path for r in calls.requests] == ["/v1internal:writeTrajectoryAcls", "/v1internal:streamGenerateContent",
                                                   "/v1internal:streamGenerateContent"]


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
    # Bounds pass through as Vertex Schema types them: counts as strings, numbers as numbers.
    assert antigravity_payload._vertex_schema({"type": "string", "minLength": 1, "maxLength": 40, "pattern": "[a-z]+"}) == {
        "type": "STRING", "minLength": "1", "maxLength": "40"}
    assert antigravity_payload._vertex_schema({"type": "integer", "minimum": 500, "maximum": 10_000, "default": 1}) == {
        "type": "INTEGER", "minimum": 500, "maximum": 10000}
    assert antigravity_payload._vertex_schema({"type": "array", "minItems": 2, "maxItems": 0, "items": {"type": "string"}}) == {
        "type": "ARRAY", "minItems": "2", "items": {"type": "STRING"}}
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
    assert labels["model_enum"] == "MODEL_PLACEHOLDER_M405"
    assert labels["used_claude"] == labels["used_claude_conservative"] == labels["used_non_gemini_model"] == "true"
    assert payload["request"]["generationConfig"] == {"maxOutputTokens": 128000, "thinkingConfig": {"includeThoughts": True, "thinkingLevel": "HIGH"}}
    low = antigravity_payload.build_generate_payload(
        {"messages": [{"role": "user", "content": "hi"}], "reasoning_effort": "low"}, "claude-sonnet-5-5"
    )
    assert low["model"] == "claude-sonnet-5-5-low" and low["request"]["labels"]["model_enum"] == "MODEL_PLACEHOLDER_M403"
    gemini = antigravity_payload.build_generate_payload({"messages": [{"role": "user", "content": "hi"}]}, "gemini-4-neon")
    assert gemini["request"]["generationConfig"]["maxOutputTokens"] == 262144


def test_claude_turns_replay_in_agys_claude_shape(pool, monkeypatch):
    """The frame shapes agy 1.5.21 received for Claude Opus 5.5 and the turns it
    sent back (captured 2026-12-04; signatures shortened): thinking streams as
    unsigned thought parts closed by an empty signed one, and the replay puts
    that signature on the part after the thought. An empty text part carrying
    it was a 400 (messages.N.content.M.text.text: Field required)."""
    def part(p, finish=None):
        c = {"content": {"role": "model", "parts": [p]}}
        return {"response": {"candidates": [{**c, "finishReason": finish} if finish else c]}}

    call = {"id": "toolu_vrtx_01", "name": "read_file", "args": {"Path": "/x/second.txt"}}
    events = [
        part({"text": ""}),
        part({"thought": True, "text": "I'm checking "}),
        part({"thought": True, "text": "primes."}),
        part({"thought": True, "thoughtSignature": "SIG-CALL", "text": ""}),
        part({"functionCall": call}),
        part({"text": ""}, finish="STOP"),
    ]
    body = {"model": "antigravity/claude-opus-5-5", "messages": [{"role": "user", "content": "go"}]}
    with http(lambda req: ok_stream(*events), monkeypatch):
        _result, frames = chat(pool, body)
    thinking = next(f["choices"][0]["delta"]["claude_thinking"] for f in frames if "claude_thinking" in f["choices"][0]["delta"])
    assert thinking == [{"thinking": "I'm checking primes.", "signature": "SIG-CALL", "tool_call_id": "toolu_vrtx_01", "tool_index": 0}]

    events = [part({"thought": True, "text": "Easy."}), part({"thought": True, "thoughtSignature": "SIG-TEXT", "text": ""}),
              part({"text": "Yes."}), part({"text": ""}, finish="STOP")]
    with http(lambda req: ok_stream(*events), monkeypatch):
        _result, frames = chat(pool, body)
    answer = next(f["choices"][0]["delta"]["claude_thinking"] for f in frames if "claude_thinking" in f["choices"][0]["delta"])
    assert answer == [{"thinking": "Easy.", "signature": "SIG-TEXT", "after_text": True}]

    tool_call = {"id": "toolu_vrtx_01", "type": "function", "function": {"name": "read_file", "arguments": '{"Path":"/x/second.txt"}'}}
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "claude_thinking": thinking, "tool_calls": [tool_call]},
        {"role": "tool", "tool_call_id": "toolu_vrtx_01", "content": "lazy dog"},
        {"role": "assistant", "content": "Yes.", "claude_thinking": answer},
        {"role": "user", "content": "thanks"},
    ]
    contents = antigravity_payload.build_generate_payload({"messages": messages}, "claude-opus-5-5")["request"]["contents"]
    assert contents[1:] == [
        {"role": "model", "parts": [{"text": "I'm checking primes.", "thought": True},
                                    {"functionCall": call, "thoughtSignature": "SIG-CALL"}]},
        # Claude's tool results are a user-role turn (Gemini's a model-role one).
        {"role": "user", "parts": [{"functionResponse": {"id": "toolu_vrtx_01", "name": "read_file", "response": {"output": "lazy dog"}}}]},
        {"role": "model", "parts": [{"text": "Easy.", "thought": True}, {"text": "Yes.", "thoughtSignature": "SIG-TEXT"}]},
        {"role": "user", "parts": [{"text": "thanks"}]},
    ]
    # A turn stored before the fix kept the signature without its place: it goes
    # on the call, never on an empty text part.
    messages[1] = {**messages[1], "claude_thinking": [{"thinking": "", "signature": "SIG-OLD", "after_text": False}]}
    old = antigravity_payload.build_generate_payload({"messages": messages[:3]}, "claude-opus-5-5")["request"]["contents"]
    assert old[1]["parts"] == [{"functionCall": call, "thoughtSignature": "SIG-OLD"}]


def test_eof_without_terminal_frame_is_not_a_success(pool, monkeypatch):
    body = {"messages": [{"role": "user", "content": "hello"}]}
    with http(lambda req: ok_stream({"response": {"usageMetadata": {"promptTokenCount": 3}}}), monkeypatch):
        aggregate, _ = chat(pool, {**body, "stream": False})
        pool_pick.reset_health()
        result, frames = chat(pool, body)
    assert result.stream.usage["stream_status"] == "failed"
    assert frames[-1]["error"]["type"] == "upstream_protocol_error"
    assert aggregate.status == 502


def test_bad_usage_count_does_not_interrupt_a_reply(pool, monkeypatch):
    event = {"response": {"candidates": [{"finishReason": "STOP"}], "usageMetadata": {
        "promptTokenCount": "unknown", "candidatesTokenCount": 2}}}
    with http(lambda req: ok_stream(event), monkeypatch):
        result, frames = chat(pool, {"messages": [{"role": "user", "content": "hello"}]})
    assert result.stream.usage["stream_status"] == "complete"
    assert usage_of(frames)["total_tokens"] == 2


def test_relink_keeps_the_same_donors_row(pool):
    owner, _, source = pool
    profile = {"email": "other@example.test"}
    cid = antigravity.store_tokens(source.source_id, {"access_token": "first", "refresh_token": "saved"}, owner, profile=profile)
    assert antigravity.store_tokens(source.source_id, {"access_token": "second"}, owner, profile=profile) == cid
    assert extra_of(cid)["refresh_token"] == "saved"


def test_new_plan_name_without_id_replaces_the_previous_tier(fresh_db, monkeypatch):
    cred = account("antigravity", user(), {
        "auth_kind": "oauth", "access_token": "at-1", "expires_at": iso(86400),
        "tier_id": "g1-ultra-tier", "plan_type": "Google AI Ultra"})

    def upstream(request):
        if _call_name(request) == "loadCodeAssist":
            return httpx.Response(200, json={"paidTier": {"name": "Google AI Pro"}})
        return httpx.Response(200, json={"buckets": [{"bucketId": "gemini-weekly", "window": "weekly",
                                                      "resetTime": iso(86400), "remainingFraction": 0.5}]})

    with http(upstream, monkeypatch):
        billing = run(antigravity.refresh_quota(row(cred), force=True))
    assert billing["plan_type"] == "Google AI Pro"
    assert not billing["tier_id"] and not extra_of(cred).get("tier_id")


def test_quota_refresh_rereads_the_tier_when_use_falls_or_the_last_read_is_old(fresh_db, monkeypatch):
    owner = user()
    reset = "2030-01-01T00:00:00Z"
    cred = account("antigravity", owner, {
        "auth_kind": "oauth", "access_token": "at-1", "expires_at": iso(86400), "project_id": "aicode-consumers",
        "tier_id": "g1-pro-tier", "plan_type": "Google AI Pro",
        "billing": {"tier_checked_at": iso(0), "windows": [{"id": "gemini-weekly", "percent": 60.0, "resets_at": reset}]}})
    used = [0.6]

    def upstream(request):
        name = _call_name(request)
        if name == "loadCodeAssist":
            return httpx.Response(200, json={"cloudaicompanionProject": "aicode-consumers",
                                             "paidTier": {"id": "g1-ultra-tier", "name": "Google AI Ultra"}})
        if name == "retrieveUserQuotaSummary":
            return httpx.Response(200, json={"buckets": [{"bucketId": "gemini-weekly", "window": "weekly",
                                                          "resetTime": reset, "remainingFraction": 1 - used[0]}]})
        return httpx.Response(404)

    def refresh():
        with http(upstream, monkeypatch) as calls:
            run(antigravity.refresh_quota(row(cred), force=True))
        return sum(_call_name(r) == "loadCodeAssist" for r in calls.requests)

    used[0] = 0.65
    assert refresh() == 0
    used[0] = 0.12
    assert refresh() == 1 and extra_of(cred)["plan_type"] == "Google AI Ultra"
    used[0] = 0.2
    assert refresh() == 0
    billing = extra_of(cred)["billing"]
    from app import accounts
    accounts.update_extra(cred, {**extra_of(cred), "billing": {**billing, "tier_checked_at": iso(-antigravity.TIER_TTL - 60)}})
    assert refresh() == 1
