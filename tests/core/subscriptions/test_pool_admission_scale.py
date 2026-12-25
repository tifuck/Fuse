"""Admission, quota amplification and scoped reads through real pool sources."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from app import api, chat_runs, db
from app.proxy import UsageStream
from app.sources import chatgpt, http_pool, pool_pick, pool_policy, pool_refresh, pool_session

from ._support import account, http, iso, run, user
from .test_chatgpt import linked, ok_stream
from .test_zai import pool, reply


BODY = {"model": "glm-5.3", "messages": [{"role": "user", "content": "hi"}]}


def test_parallel_streams_have_a_hard_limit_even_before_the_first_byte(pool):
    owner, cid, source, upstream = pool

    async def stream(*args):
        async def chunks():
            yield b"data: [DONE]\n\n"

        return 200, None, UsageStream(chunks(), {}), {}, {}

    upstream.side_effect = stream

    async def burst():
        n = pool_pick.MAX_IN_FLIGHT
        results = await asyncio.gather(*(source.chat(dict(BODY, stream=True), user_id=owner) for _ in range(n + 4)))
        accepted = [r for r in results if r.stream]
        assert len(accepted) == upstream.await_count == pool_pick.in_flight(cid) == n
        assert all(r.status == 503 and r.response_headers["Retry-After"] for r in results if not r.stream)
        for result in accepted:
            await result.stream.aclose()
            await result.stream.aclose()
        assert pool_pick.in_flight(cid) == 0

    run(burst())


def test_saturated_pin_is_not_moved_or_overcommitted_and_new_turns_spill(pool, monkeypatch):
    owner, pin, source, upstream = pool
    spare = account("zai", owner, {"api_key": "other"})
    pool_session.bind("zai", "warm", pin)
    monkeypatch.setattr(pool_pick, "MAX_IN_FLIGHT", 1)
    assert pool_pick.reserve(pin)
    assert not pool_pick.reserve(pin)
    assert run(source.chat(BODY, session_id="warm", user_id=owner)).status == 503
    assert pool_session.lookup("zai", "warm") == pin
    assert run(source.chat(BODY, user_id=owner)).credential_id == spare
    assert upstream.await_count == 1 and pool_pick.in_flight(pin) == 1


def test_process_limit_returns_retry_after_without_billing_an_account(pool, monkeypatch):
    owner, cid, _, upstream = pool
    monkeypatch.setattr(pool_pick, "MAX_POOL_IN_FLIGHT", 1)
    assert pool_pick.reserve(cid + 1)
    response = run(api.dispatch_chat(chat_runs.internal_request(owner), {"id": owner}, dict(BODY)))
    assert response.status_code == 503 and response.headers["retry-after"] == "2"
    upstream.assert_not_awaited()
    assert not db.fetchall("SELECT id FROM usage_events WHERE credential_id IS NOT NULL")


def test_cancellation_releases_the_slot(pool):
    owner, cid, source, upstream = pool

    async def go():
        started = asyncio.Event()

        async def stalled(*args):
            started.set()
            await asyncio.Event().wait()

        upstream.side_effect = stalled
        request = asyncio.create_task(source.chat(BODY, user_id=owner))
        await started.wait()
        assert pool_pick.in_flight(cid) == 1
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        assert pool_pick.in_flight(cid) == 0

    run(go())


def test_quota_walk_is_bounded_and_exhausted_accounts_are_not_reprobed(pool):
    owner, first, source, upstream = pool
    n = pool_pick.MAX_ACCOUNTS
    ids = [first] + [account("zai", owner, {"api_key": f"other-{i}"}) for i in range(n)]
    upstream.return_value = reply(429, {"error": {"message": "owner's private rejection"}})
    result = run(source.chat(BODY, user_id=owner))
    assert result.status == 429 and upstream.await_count == n
    charged = [a["credential_id"] for a in result.attempts] + [result.credential_id]
    assert len(charged) == len(set(charged)) == n
    assert all(not pool_pick.in_flight(cid) for cid in ids)
    assert run(source.chat(BODY, user_id=owner)).status == 429
    blocked = run(source.chat(BODY, user_id=owner))
    assert blocked.status == 429 and blocked.credential_id is None and not blocked.attempts
    assert upstream.await_count == len(ids) and "private" not in str(blocked.body)
    pool_pick.lift_limit(first)
    upstream.return_value = reply()
    assert run(source.chat(BODY, user_id=owner)).credential_id == first


def test_quota_failover_charges_each_attempt_once(pool):
    owner, first, _, upstream = pool
    second = account("zai", owner, {"api_key": "second"})
    upstream.side_effect = [reply(429), reply()]
    response = run(api.dispatch_chat(chat_runs.internal_request(owner), {"id": owner}, dict(BODY)))
    assert response.status_code == 200
    rows = db.fetchall("SELECT credential_id, request_status, count_request, prompt_tokens FROM usage_events ORDER BY id")
    assert [(r["credential_id"], r["request_status"], r["count_request"], r["prompt_tokens"]) for r in rows] == [
        (first, "failed", 0, 1), (second, "success", 1, 1)]


def test_pinned_loan_still_counts_its_siblings_towards_daily_cap(pool, monkeypatch):
    owner, pin, source, upstream = pool
    other = account("zai", owner, {"api_key": "other"})
    borrower = user("borrower@core.test")
    pool_policy.set_lending(owner, "zai", {"caps": {"person": 10}}, {})
    pool_session.bind("zai", "warm", pin)
    monkeypatch.setattr(pool_policy, "used_today", lambda sid: {(other, borrower): 10})
    with pool_policy.request(BODY["model"]):
        result = run(source.chat(BODY, session_id="warm", user_id=borrower))
        assert result.status == 429 and pool_policy.skipped() == {"capped"}
    upstream.assert_not_awaited()


def test_warm_pin_reads_and_refreshes_only_its_own_row(fresh_db, monkeypatch):
    owner = user()
    pin = account("chatgpt", owner, linked(expires_at=iso(-1)))
    account("chatgpt", owner, linked(expires_at=iso(-1)))
    pool_session.bind("chatgpt", "warm", pin)
    source = chatgpt.ChatGPTSource({"id": pool_policy.source_id("chatgpt"), "name": "ChatGPT"}, {}, [])
    monkeypatch.setattr(chatgpt, "refresh_pool_usage", AsyncMock())
    refresh = AsyncMock(return_value=True)
    monkeypatch.setattr(chatgpt, "refresh_one", refresh)
    fetched = []
    fetchall = db.fetchall

    def counted(sql, *args):
        rows = fetchall(sql, *args)
        if "FROM credentials" in sql and "extra" in sql:
            fetched.extend(r["id"] for r in rows)
        return rows

    monkeypatch.setattr(db, "fetchall", counted)
    with http([ok_stream()], monkeypatch):
        result = run(source.chat(dict(BODY, model="gpt-6.1-sol"), session_id="warm", user_id=owner))
    assert result.status == 200 and result.credential_id == pin
    assert fetched == [pin, pin] and [call.args[0]["id"] for call in refresh.await_args_list] == [pin]


def test_rotation_rechecks_lending_before_sending(fresh_db, monkeypatch):
    donor, borrower = user(), user("borrower@core.test")
    cid = account("chatgpt", donor, linked(expires_at=iso(-1)))
    source = chatgpt.ChatGPTSource({"id": pool_policy.source_id("chatgpt"), "name": "ChatGPT"}, {}, [])

    async def revoke(cred):
        pool_policy.set_user_pref(donor, "chatgpt", share="private")
        return True

    monkeypatch.setattr(chatgpt, "refresh_pool_usage", AsyncMock())
    monkeypatch.setattr(chatgpt, "refresh_one", revoke)
    with http([], monkeypatch) as calls:
        result = run(source.chat(dict(BODY, model="gpt-6.1-sol"), user_id=borrower))
    assert result.status == 403 and not calls.requests and not pool_pick.in_flight(cid)


def test_refresh_timeout_releases_slot_without_dispatching_stale_token(fresh_db, monkeypatch):
    owner = user()
    cid = account("chatgpt", owner, linked(expires_at=iso(-1)))
    source = chatgpt.ChatGPTSource({"id": pool_policy.source_id("chatgpt"), "name": "ChatGPT"}, {}, [])

    async def stuck(rows):
        assert pool_pick.in_flight(cid) == 1
        await asyncio.Event().wait()

    monkeypatch.setattr(chatgpt, "refresh_pool_usage", AsyncMock())
    monkeypatch.setattr(chatgpt, "refresh_due", stuck)
    monkeypatch.setattr(pool_refresh, "REFRESH_WAIT", 0)
    with http([], monkeypatch) as calls:
        result = run(source.chat(dict(BODY, model="gpt-6.1-sol"), user_id=owner))
    assert result.status == 503 and not calls.requests and not pool_pick.in_flight(cid)


def test_shared_transport_limits_socket_wait_not_generation():
    async def go():
        client = http_pool.client(300)
        assert 0 < client.timeout.pool < 1 and client.timeout.read == 300
        assert 0 < http_pool._LIMITS.max_connections < 1000
        await http_pool.aclose_all()

    run(go())
