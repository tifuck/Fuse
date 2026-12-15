"""An interrupted generation stays on the account that accepted it."""
import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from app import zai_start
from app.sources import pool_pick, zai

from ._support import account, events, http, iso, run
from .test_chatgpt import linked as chatgpt_link, pool as chatgpt_pool
from .test_claude import pool as claude_pool
from .test_devin import Upstream, chat as devin_chat, chat_requests, msg, pool as devin_pool, trailer
from .test_zai_start import ask, balance_payload, linked, pool as zai_pool


MESSAGES = [{"role": "user", "content": "hi"}]


def _timeout(start):
    async def broken():
        yield events([start]).encode()
        raise httpx.ReadTimeout("stalled")

    return httpx.Response(200, content=broken())


def _interrupted(result, status):
    assert result.status == status and not result.attempts
    assert result.usage["failure_phase"] == "response_received"
    assert (result.usage["usage_status"], result.usage["prompt_tokens"]) == ("partial", 17)
    assert "_fuse_usage" not in result.body
    if result.credential_id:
        assert pool_pick.in_flight(result.credential_id) == 0


def test_chatgpt_nonstream_timeout_keeps_the_original_account_and_usage(chatgpt_pool, monkeypatch):
    owner, source = chatgpt_pool
    for i in range(2):
        account("chatgpt", owner, chatgpt_link(access_token=f"at-{i}"))
    start = {"type": "response.created", "response": {"id": "r", "usage": {"input_tokens": 17}}}
    with http(lambda request: _timeout(start), monkeypatch) as calls:
        result = run(source.chat({"model": "gpt-6.1-sol", "messages": MESSAGES}, user_id=owner))
    assert len(calls.requests) == 1
    _interrupted(result, 504)


START = {"type": "message_start", "message": {"id": "m", "usage": {"input_tokens": 17}}}


def test_claude_nonstream_timeout_never_retries_an_accepted_request(claude_pool, monkeypatch):
    owner, _, source = claude_pool
    account("claude", owner, {"auth_kind": "oauth", "access_token": "at-2", "expires_at": iso(3600)})
    with http(lambda request: _timeout(START), monkeypatch) as calls:
        result = run(source.chat({"model": "claude/claude-sonnet-5-5", "messages": MESSAGES}, user_id=owner))
    assert len(calls.requests) == 1
    _interrupted(result, 504)


@pytest.mark.parametrize("tail,status", [
    (b"", 502),
    (trailer({"code": "resource_exhausted", "message": "daily quota used"}), 429),
])
def test_devin_partial_reply_never_replays_on_another_account(devin_pool, monkeypatch, tail, status):
    account("devin", devin_pool[0], {"api_key": "devin-session-token$second"})
    first = msg("partial", usage={2: 17, 3: 3}) + tail
    with http(Upstream(first, msg("replayed") + trailer()), monkeypatch) as calls:
        result, _ = devin_chat(devin_pool, stream=False)
    assert len(chat_requests(calls)) == 1
    _interrupted(result, status)
    assert result.usage["completion_tokens"] == 3


def test_devin_trailer_only_quota_refusal_can_fail_over(devin_pool, monkeypatch):
    account("devin", devin_pool[0], {"api_key": "devin-session-token$second"})
    rejected = trailer({"code": "resource_exhausted", "message": "daily quota used"})
    with http(Upstream(rejected, msg("ok") + trailer()), monkeypatch) as calls:
        result, _ = devin_chat(devin_pool, stream=False)
    assert len(chat_requests(calls)) == 2 and result.status == 200
    assert [a["status"] for a in result.attempts] == [429]


@pytest.mark.parametrize("started", [False, True])
def test_only_a_first_event_refusal_can_fall_back_to_the_coding_plan(zai_pool, monkeypatch, started):
    owner, source, coding = zai_pool
    linked(owner, balance_payload())
    monkeypatch.setattr(zai_start, "note_used", lambda user_id: None)
    refusal = {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}
    body = events([START, refusal] if started else [refusal])
    with http([httpx.Response(200, content=body)], monkeypatch):
        result = ask(source, owner)
    if started:
        coding.assert_not_awaited()
        _interrupted(result, 502)
    else:
        coding.assert_awaited_once()
        assert result.status == 200 and zai.ROUTE_NOTICE in result.response_headers


def test_start_plan_accepted_but_interrupted_does_not_charge_the_coding_plan(zai_pool, monkeypatch):
    owner, source, coding = zai_pool
    linked(owner, balance_payload())
    monkeypatch.setattr(zai_start, "note_used", lambda user_id: None)
    with http(lambda request: _timeout(START), monkeypatch):
        result = ask(source, owner)
    _interrupted(result, 504)
    coding.assert_not_awaited()
    assert zai.ROUTE_NOTICE not in result.response_headers


@pytest.mark.parametrize("exc,can_retry", [(httpx.ConnectTimeout, True), (httpx.ReadTimeout, False),
                                            (httpx.RemoteProtocolError, False)])
def test_start_plan_only_retries_a_transport_failure_before_send(zai_pool, monkeypatch, exc, can_retry):
    owner, source, coding = zai_pool
    linked(owner, balance_payload())
    monkeypatch.setattr(zai_start, "note_used", lambda user_id: None)

    def broken(request):
        raise exc("unavailable")

    with http(broken, monkeypatch):
        result = ask(source, owner)
    if can_retry:
        coding.assert_awaited_once()
        assert result.status == 200 and zai.ROUTE_NOTICE in result.response_headers
    else:
        coding.assert_not_awaited()
        assert result.status in (502, 504) and result.usage["failure_phase"] == "request_sent"


@pytest.mark.parametrize("spent", [True, False])
def test_start_plan_refreshes_on_the_loop_after_threaded_lookup_or_refusal(zai_pool, monkeypatch, spent):
    owner, source, coding = zai_pool
    linked(owner, balance_payload() if spent else None)
    refreshed = AsyncMock()
    monkeypatch.setattr(zai_start, "refresh_balance", refreshed)
    monkeypatch.setattr(zai_start, "_refreshing", set())

    async def go():
        result = await source.chat({"model": "glm-5.4", "messages": MESSAGES}, user_id=owner)
        assert result.status == 200 and not zai_start._refreshing

    refused = httpx.Response(429, json={"error": {"code": "1005", "message": "quota exhausted"}})
    with http([refused] if spent else [], monkeypatch):
        asyncio.run(go())
    coding.assert_awaited_once()
    refreshed.assert_awaited_once_with(owner, force=True)
