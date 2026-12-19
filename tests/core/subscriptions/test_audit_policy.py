"""Stale sign-in replies and replay of interrupted pool requests."""
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.providers import auth_flows, logins
from app.sources import antigravity, claude, pool_pick
from tests.core.auth._support import sign_in, web_client

from ._support import account, http, user
from .test_antigravity import agy_sse, chat, ok_stream, pool


@pytest.mark.parametrize("kind,provider", [("claude", claude), ("antigravity", antigravity)])
@pytest.mark.parametrize("restart", [False, True])
def test_paste_completion_cannot_link_after_cancel_or_restart(fresh_db, monkeypatch, kind, provider, restart):
    uid = user()
    logins.put(uid, kind, {"verifier": "first", "state": "one"})

    async def exchange(*args):
        logins.drop(uid, kind)
        if restart:
            logins.put(uid, kind, {"verifier": "next", "state": "two"})
        return {"access_token": "test-token"}

    monkeypatch.setattr(provider, "exchange_code", AsyncMock(side_effect=exchange))
    monkeypatch.setattr(claude, "fetch_profile", AsyncMock(return_value={}))
    monkeypatch.setattr(antigravity, "fetch_userinfo", AsyncMock(return_value={}))
    monkeypatch.setattr(antigravity, "load_code_assist", AsyncMock(return_value=(200, {})))
    monkeypatch.setattr(antigravity, "_session_start", AsyncMock())
    monkeypatch.setattr(provider, "store_tokens", Mock(return_value=1))
    with web_client() as web:
        sign_in(web, uid)
        result = web.post(f"/sources/{kind}/complete", data={"code": "test-code#one"}, follow_redirects=False)
    assert result.status_code == 303
    provider.exchange_code.assert_awaited_once()
    provider.store_tokens.assert_not_called()
    assert (logins.get(uid, kind) or {}).get("state") == ("two" if restart else None)


def test_terminal_poll_does_not_remove_a_new_device_attempt(fresh_db):
    uid = user()
    old = logins.put(uid, "kimi", {"device_code": "first"})
    new = logins.put(uid, "kimi", {"device_code": "second"})
    auth_flows.device_step(uid, "kimi", "Kimi", old, {"error": "expired_token"})
    assert logins.get(uid, "kimi") == new


@pytest.mark.parametrize("failure", ["eof", "read", "sent", "connect"])
def test_antigravity_fails_over_only_before_send(pool, monkeypatch, failure):
    owner, first, _ = pool
    second = account("antigravity", owner, {"access_token": "at-2", "project_id": "p2"})
    calls = []

    async def interrupted():
        yield agy_sse({"response": {"candidates": [{"content": {"parts": [{"text": "partial"}]}}],
                                    "usageMetadata": {"promptTokenCount": 17}}}).encode()
        if failure == "read":
            raise httpx.ReadError("interrupted")

    def upstream(request):
        if "streamGenerateContent" not in request.url.path:
            return httpx.Response(200, json={})
        calls.append(request)
        if len(calls) > 1:
            return ok_stream()
        if failure == "connect":
            raise httpx.ConnectTimeout("offline")
        if failure == "sent":
            raise httpx.RemoteProtocolError("lost headers")
        return httpx.Response(200, content=interrupted())

    with http(upstream, monkeypatch):
        result, _ = chat(pool, {"messages": [{"role": "user", "content": "hi"}], "stream": False})
    assert not pool_pick.in_flight(first) and not pool_pick.in_flight(second)
    if failure == "connect":
        assert len(calls) == 2 and result.status == 200 and result.credential_id == second
    else:
        assert len(calls) == 1 and result.status == 502 and result.credential_id == first and not result.attempts
        assert result.usage["failure_phase"] == ("request_sent" if failure == "sent" else "response_received")
        if failure == "eof":
            assert result.usage["prompt_tokens"] == 17 and result.usage["usage_status"] == "partial"
