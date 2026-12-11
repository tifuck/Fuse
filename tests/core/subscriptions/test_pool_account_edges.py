"""Pool account edges shared by the OAuth pools: no usage call without a
token, a refused grant posted once, unknown quota, a re-added key, and a
quota read that outlives its waiter."""
import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import settings
from app.sources import chatgpt, claude, cursor, kimi, zai
from tests.core.subscriptions._support import account, http, iso, row, run, user


@pytest.mark.parametrize("provider", [chatgpt, claude, kimi, cursor])
def test_missing_access_token_does_not_call_usage_endpoint(fresh_db, monkeypatch, provider):
    cid = account(provider.__name__.split(".")[-1], user(), {}, secret="")
    refresh = provider.refresh_usage if provider is chatgpt else provider.refresh_quota
    with http(lambda request: pytest.fail("missing token sent upstream"), monkeypatch):
        assert run(refresh(row(cid), force=True))["last_error"] == "missing key"


@pytest.mark.parametrize("provider, status, code", [(chatgpt, 401, "refresh_token_reused"), (cursor, 400, "invalid_grant")])
def test_expired_account_with_dead_grant_is_disabled(fresh_db, monkeypatch, provider, status, code):
    monkeypatch.setattr(settings, "oauth_refresh_enabled", True)
    cid = account(provider.__name__.split(".")[-1], user(), {
        "access_token": "old-access", "refresh_token": "old-refresh", "expires_at": iso(-60),
    })
    with http(lambda request: httpx.Response(status, json={"error": code}), monkeypatch) as calls:
        assert run(provider.refresh_one(row(cid))) is False
        assert run(provider.refresh_one(row(cid))) is False
    assert len(calls.requests) == 1
    assert row(cid)["disabled"]


def test_cursor_without_remaining_has_unknown_quota_and_keeps_zero_remaining():
    assert cursor.parse_usage_payload({"planUsage": {"limit": 100}})["credit_usage_percent"] is None
    assert cursor.parse_usage_payload({"planUsage": {"limit": 100, "remaining": 0}})["credit_usage_percent"] == 100


def test_cursor_readding_same_key_without_account_id_reuses_row(fresh_db, monkeypatch):
    owner = user()
    sid = cursor.ensure_cursor_source()
    monkeypatch.setattr(cursor, "exchange_api_key", AsyncMock(side_effect=[
        ({"access_token": "access-token-one", "refresh_token": ""}, ""),
        ({"access_token": "access-token-two", "refresh_token": ""}, ""),
    ]))
    monkeypatch.setattr(cursor, "refresh_quota", AsyncMock())
    cid, err = run(cursor.add_api_key(sid, "cursor-key-example", owner))
    assert cid and not err
    assert run(cursor.add_api_key(sid, "cursor-key-example", owner)) == (cid, "")


def test_quota_refresh_keeps_running_after_the_waiter_leaves(fresh_db, monkeypatch):
    cid = account("claude", user(), {"access_token": "old-access", "refresh_token": "old-refresh"})

    async def check():
        started, resume, persisted = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def refresh(cred):
            started.set()
            await resume.wait()
            persisted.set()
            return False

        monkeypatch.setattr(claude, "_refresh_one_unlocked", refresh)
        monkeypatch.setattr(claude, "fetch_usage", AsyncMock(return_value=(None, "unavailable")))
        monkeypatch.setattr(claude, "fetch_profile", AsyncMock(return_value=None))
        task = asyncio.create_task(claude.refresh_quota(row(cid), force=True))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        resume.set()
        await asyncio.wait_for(persisted.wait(), 1)

    run(check())


def test_usage_parsers_leave_missing_reset_times_blank():
    assert cursor.parse_usage_payload({"billingCycleEnd": 0})["period_end"] == ""
    assert cursor.parse_usage_payload({"billingCycleEnd": 1767225600000})["period_end"] == "2026-01-01T00:00:00Z"
    quota = zai.parse_quota_payload({"limits": [{"type": "TOKENS_LIMIT", "unit": 3, "number": 5,
                                                "percentage": 15, "nextResetTime": 0}]})
    assert quota["windows"][0]["reset_at"] == ""
