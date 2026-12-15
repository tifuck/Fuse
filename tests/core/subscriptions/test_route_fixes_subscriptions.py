"""Native token budgets, Cursor accounting and Z.AI preview eligibility."""
import time
from unittest.mock import AsyncMock

from app import zai_start
from app.sources import claude_payload, cursor, devin_payload, pool_session

from ._support import run, user
from .test_cursor import FakeRun, chat, pool
from .test_zai_start import linked


def test_claude_and_devin_honor_completion_budgets(fresh_db):
    body = {"max_completion_tokens": 17, "messages": [{"role": "user", "content": "hi"}]}
    assert claude_payload.build_messages_payload(body, "claude-sonnet-5-5")["max_tokens"] == 17
    request = devin_payload.build_chat_request(body, token="test-token", user_jwt="", model_uid="m", cascade_id="c")
    assert request["configuration"]["max_tokens"] == 17


def test_closing_cursor_at_done_keeps_usage_and_pin(pool):
    owner, cid, src = pool

    async def read():
        result = await src.chat({"model": "auto", "stream": True, "messages": [{"role": "user", "content": "next"}]},
                                user_id=owner, session_id="fx:done")
        async for chunk in result.stream:
            if chunk.strip() == b"data: [DONE]":
                break
        else:
            raise AssertionError("no [DONE]")
        await result.stream.aclose()
        return result.stream.usage

    usage = run(read())
    assert (usage["stream_status"], usage["total_tokens"]) == ("complete", 22)
    assert pool_session.lookup("cursor", "fx:done") == cid


def test_cursor_terminal_failure_is_not_an_extra_attempt(pool, monkeypatch):
    _, cid, _ = pool
    monkeypatch.setattr(cursor, "refresh_one", AsyncMock(return_value=True))
    FakeRun.fail = [401, 400]
    result, _ = run(chat(pool, [{"role": "user", "content": "hi"}]))
    assert (result.status, result.credential_id) == (400, cid)
    assert result.attempts == [{"credential_id": cid, "status": 401, "usage": {}}]


def test_an_account_preview_filters_claimable_promos_including_an_empty_list(fresh_db, monkeypatch):
    uid = user()
    linked(uid)
    offers = [{"plan_id": p, "source": "preview"} for p in ("mine", "other")]
    monkeypatch.setattr(zai_start, "_promo_memo", (time.time(), offers))
    assert zai_start.open_promos(uid) == offers
    zai_start.save_claimable(uid, offers[:1])
    assert zai_start.open_promos(uid) == offers[:1]
    zai_start.save_claimable(uid, [])
    assert zai_start.open_promos(uid) == []
