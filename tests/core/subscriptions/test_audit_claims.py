"""Z.ai Start Plan claims belong to one account; sign-in actions to one attempt."""
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from app import notices, zai_start
from app.providers import logins
from app.sources import zcode
from tests.core.auth._support import sign_in, web_client

from ._support import http, run, user


@pytest.fixture
def linked(fresh_db, monkeypatch):
    uid = user()
    monkeypatch.setattr(zai_start, "captcha_config", AsyncMock(return_value={"region": "sgp"}))
    monkeypatch.setattr(zai_start, "_promo_memo", None)
    zai_start.save_link(uid, {"jwt": "first", "zcode_user_id": "a"})
    zai_start._upsert_promo({"plan_id": "gift", "source": "touch"}, time.time())
    return uid


@pytest.mark.parametrize("status, body", [
    (429, {"msg": "slow down"}), (503, {"msg": "busy"}), (200, {"code": 0, "data": ["unexpected"]}),
])
def test_transient_claim_leaves_offer_and_notice_open(linked, monkeypatch, status, body):
    notices.post(linked, zai_start.NOTICE_KEY, title="Free tokens")
    expired = {"plans": [{"plan_id": "gift", "status": "expired"}]}
    responses = [httpx.Response(status, json=body), httpx.Response(200, json={"code": 0, "data": expired})]
    with http(responses, monkeypatch) as upstream:
        result = run(zai_start.claim(linked, "gift", "proof"))
    assert not result["ok"] and result["status"] == "retry"
    assert [r.method for r in upstream.requests] == ["POST", "GET"]
    assert not zai_start.claims(linked) and zai_start.open_promos(linked)
    assert notices.list_open(linked)


def test_uncertain_claim_reconciles_a_dated_grant_without_replaying_proof(linked, monkeypatch):
    active = {"plans": [{"plan_id": "gift-0817", "status": "active"}]}
    with http([httpx.Response(503), httpx.Response(200, json={"code": 0, "data": active})], monkeypatch) as upstream:
        result = run(zai_start.claim(linked, "gift", "proof"))
    assert result["ok"] and result["status"] == "claimed"
    assert [r.method for r in upstream.requests] == ["POST", "GET"]
    assert zai_start.claims(linked)["gift"]["status"] == "claimed"
    assert not zai_start.open_promos(linked)


def test_timeout_cannot_be_confirmed_by_a_cached_balance(linked, monkeypatch):
    active = {"plans": [{"plan_id": "gift", "status": "active"}]}
    with http([httpx.Response(200, json={"code": 0, "data": active})], monkeypatch):
        run(zai_start.refresh_balance(linked))
    monkeypatch.setattr(zcode, "claim", AsyncMock(side_effect=zcode.ZCodeError("Z.ai unreachable: ReadTimeout")))
    with http([httpx.Response(503)], monkeypatch):
        assert run(zai_start.claim(linked, "gift", "proof"))["status"] == "retry"


@pytest.mark.parametrize("unlink", [True, False])
def test_claims_survive_renewal_but_not_unlink_or_account_change(linked, monkeypatch, unlink):
    with http([httpx.Response(200, json={"code": 1006, "msg": "Sold out"})], monkeypatch):
        assert run(zai_start.claim(linked, "gift", "proof"))["status"] == "failed"
    zai_start.save_link(linked, {"jwt": "renewed", "zcode_user_id": "a"})
    assert not zai_start.open_promos(linked)
    if unlink:
        zai_start.unlink(linked)
        assert not zai_start.claims(linked)
    zai_start.save_link(linked, {"jwt": "second", "zcode_user_id": "b"})
    assert not zai_start.claims(linked) and zai_start.open_promos(linked)


def test_old_page_cannot_submit_a_proof_on_a_different_account(linked, monkeypatch):
    old = zai_start.link(linked)["linked_at"]
    zai_start.save_link(linked, {"jwt": "second", "zcode_user_id": "b"})
    monkeypatch.setattr(zcode, "claim", AsyncMock(side_effect=AssertionError("wrong account")))
    with web_client() as web:
        sign_in(web, linked)
        answer = web.post("/zai/start/claim", json={"plan_id": "gift", "captcha": "proof", "linked_at": old})
    assert answer.json()["status"] == "signin"
    zcode.claim.assert_not_awaited()


def test_late_claim_cannot_close_the_offer_for_a_new_account(linked, monkeypatch):
    def reply(request):
        zai_start.unlink(linked)
        zai_start.save_link(linked, {"jwt": "second", "zcode_user_id": "b"})
        return httpx.Response(200, json={"code": 0, "data": {"plan": {"plan_id": "gift"}}})

    with http(reply, monkeypatch):
        result = run(zai_start.claim(linked, "gift", "proof"))
    assert not result["ok"]
    assert not zai_start.claims(linked) and zai_start.open_promos(linked)


@pytest.mark.parametrize("status", [200, 401])
def test_late_balance_cannot_claim_for_or_expire_a_replacement(linked, monkeypatch, status):
    def reply(request):
        zai_start.save_link(linked, {"jwt": "second", "zcode_user_id": "b"})
        return httpx.Response(status, json={"code": 0, "data": {"plans": [{"plan_id": "gift"}]}})

    with http(reply, monkeypatch):
        assert run(zai_start.refresh_balance(linked, force=True)) is None
    acct = zai_start.link(linked)
    assert not acct["expired"] and acct["balance"] is None
    assert not zai_start.claims(linked) and zai_start.open_promos(linked)


def _attempt(uid, flow):
    data = {"flow_id": flow, "poll_token": "test", "expires_at": time.time() + 600}
    return logins.put(uid, zai_start.PROVIDER, data)["_login"]


def test_stale_or_missing_attempt_cannot_poll_or_cancel_a_new_flow(fresh_db, monkeypatch):
    uid = user()
    old, current = _attempt(uid, "old"), _attempt(uid, "new")
    monkeypatch.setattr(zcode, "poll_flow", AsyncMock(return_value={"status": "pending"}))
    with web_client() as web:
        sign_in(web, uid)
        for body in ({"attempt": old}, {}):
            assert web.post("/zai/start/link/poll", json=body).status_code == 409
            assert web.post("/zai/start/link/cancel", json=body).status_code == 409
        zcode.poll_flow.assert_not_awaited()
        assert logins.get(uid, zai_start.PROVIDER)["_login"] == current
        assert web.post("/zai/start/link/poll", json={"attempt": current}).json()["pending"]
        assert web.post("/zai/start/link/cancel", json={"attempt": current}).json()["ok"]
    assert logins.get(uid, zai_start.PROVIDER) is None


@pytest.mark.parametrize("status", ["failed", "ready"])
def test_poll_finishing_after_restart_cannot_consume_new_attempt(fresh_db, monkeypatch, status):
    uid = user()
    old = _attempt(uid, "old")

    async def finish(*args):
        _attempt(uid, "new")
        return {"status": status, "jwt": "old", "zcode_user_id": "a"}

    monkeypatch.setattr(zcode, "poll_flow", finish)
    monkeypatch.setattr(zai_start, "discover", AsyncMock())
    monkeypatch.setattr(zai_start, "refresh_balance", AsyncMock())
    with web_client() as web:
        sign_in(web, uid)
        answer = web.post("/zai/start/link/poll", json={"attempt": old})
    assert answer.status_code == 409
    assert logins.get(uid, zai_start.PROVIDER)["flow_id"] == "new"
    assert zai_start.link(uid) is None
