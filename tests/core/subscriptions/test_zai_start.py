"""Z.ai Start Plan (app/zai_start.py, sources/zcode.py): free tokens claimed
through ZCode's endpoints and spent before the Coding Plan.

Balances pick the bucket that serves a model; a linked account's GLM request
goes to the Start Plan with its JWT; a spent or refused Start Plan falls back
to the Coding Plan with a notice; claims record already/failed; promos are
announced once, only to users with their own Z.ai key; the check keeps
promos and reopens a sold-out one when a new batch appears."""
import json
import time
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app import db, notices, zai_start
from app.sources import pool_badge, pool_policy, zai, zcode
from app.providers import logins
from app.security import limiter
from tests.core.auth._support import sign_in, web_client
from tests.core.subscriptions._support import account, fresh_billing, http, jwt, run, user

USAGE = {"prompt_tokens": 1, "completion_tokens": 1, "cached_tokens": 0}
REPLY = (
    {"type": "message_start", "message": {"id": "msg_1", "usage": {"input_tokens": 12, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello"}},
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 3}},
    {"type": "message_stop"},
)


def anthropic_sse(*events):
    text = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
    return httpx.Response(200, content=text.encode(), headers={"content-type": "text/event-stream"})


def balance_payload(remaining=40_000_000, total=100_000_000, effective_at=None, expires_at=None):
    now = int(time.time())
    return {
        "server_time": now,
        "plans": [{"plan_id": "weekend-5-4", "name": "Weekend Build", "status": "active",
                   "entitlements": [{"entitlement_id": "e1", "period": "once",
                                     "effective_at": effective_at if effective_at is not None else now - 60}]}],
        "balances": [{"entitlement_id": "e1", "bucket_id": "b1", "show_name": "GLM-5.4", "capabilities": ["model:GLM-5.4"],
                      "total_units": str(total), "used_units": total - remaining, "remaining_units": remaining,
                      "period_end": None, "expires_at": expires_at if expires_at is not None else now + 86400}],
    }


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    # No background balance reads: they would outlive the test's loop.
    monkeypatch.setattr(zai_start, "_refresh_later", lambda user_id: None)
    monkeypatch.setattr(zai_start, "_promo_memo", None)
    monkeypatch.setattr(zai_start, "_captcha", None)
    monkeypatch.setattr(zai_start, "_used_at", {})


def linked(uid, payload=None, *, exp_in=86400):
    token = jwt({"sub": "z1", "exp": int(time.time()) + exp_in})
    zai_start.save_link(uid, {"jwt": token, "zcode_user_id": "z1", "email": "me@z.test"})
    if payload is not None:
        zai_start._save_balance(uid, zcode.parse_balance(payload))
    return token


@pytest.fixture
def pool(fresh_db):
    owner = user()
    account("zai", owner, {"api_key": "zk-plan-1", "region": "global", "billing": fresh_billing(plan_type="pro")})
    source = zai.ZaiSource({"id": pool_policy.source_id("zai"), "name": "Z.AI"}, {}, [])
    reply = (200, {"id": "c", "usage": USAGE}, None, dict(USAGE), {})
    with patch.object(zai, "refresh_pool_quota", new_callable=AsyncMock), \
            patch.object(zai, "openai_chat", new_callable=AsyncMock, return_value=reply) as coding_plan:
        yield owner, source, coding_plan


def ask(source, owner, **body):
    return run(source.chat({"model": "glm-5.4", "messages": [{"role": "user", "content": "hi"}], **body}, user_id=owner))


def test_a_balance_names_the_bucket_that_serves_a_model_once_started_and_until_spent_or_expired():
    now = time.time()
    snap = zcode.parse_balance(balance_payload(effective_at=int(now) + 3600))
    (bucket,) = snap["buckets"]
    assert (bucket["model"], bucket["models"], bucket["total"], bucket["remaining"]) == \
        ("GLM-5.4", ["GLM-5.4"], 100_000_000, 40_000_000)
    assert zcode.bucket_for(snap, "glm-5.4", now) is None  # not started yet
    assert zcode.bucket_for(snap, "glm-5.4", now + 7200) is bucket
    assert zcode.bucket_for(snap, "glm-5.4", now, any_state=True) is bucket
    assert zcode.bucket_for(snap, "glm-5.3", now + 7200) is None
    spent = zcode.parse_balance(balance_payload(remaining=0))
    assert zcode.bucket_for(spent, "glm-5.4") is None
    gone = zcode.parse_balance(balance_payload(expires_at=int(now) - 1))
    assert zcode.bucket_for(gone, "glm-5.4") is None
    assert zcode.upstream_model("glm-5.3-flash") == "GLM-5.3-Flash" and zcode.upstream_model("glm-5-turbo") == "GLM-5-Turbo"


def test_start_plan_refuses_file_parts_without_retrying_on_the_coding_plan(pool, monkeypatch):
    owner, source, coding_plan = pool
    linked(owner, balance_payload())
    parts = [{"type": "text", "text": "inspect"}, {"type": "file", "file": {"file_data": "abc"}}]
    with http([], monkeypatch) as routed:
        result = ask(source, owner, messages=[{"role": "user", "content": parts}])
    assert result.status == 400 and "file" in result.body["error"]["message"]
    assert not routed.requests
    coding_plan.assert_not_awaited()


def test_a_linked_account_spends_its_start_plan_first_with_its_jwt(pool, monkeypatch):
    owner, source, coding_plan = pool
    token = linked(owner, balance_payload())
    with http(lambda request: anthropic_sse(*REPLY), monkeypatch) as routed:
        result = ask(source, owner, reasoning_effort="medium")

    assert result.status == 200 and result.credential_id is None
    assert result.body["choices"][0]["message"]["content"] == "hello"
    coding_plan.assert_not_awaited()
    (request,) = routed.requests
    assert str(request.url) == zcode.MESSAGES_URL
    assert request.headers["x-api-key"] == token and request.headers["authorization"] == f"Bearer {token}"
    assert request.headers["x-zcode-app-version"] and request.headers["x-device-mid"]
    sent = json.loads(request.content)
    assert sent["model"] == "GLM-5.4" and sent["output_config"] == {"effort": "high"}


def test_a_spent_start_plan_falls_back_to_the_coding_plan_and_says_so(pool, monkeypatch):
    owner, source, coding_plan = pool
    linked(owner, balance_payload())
    refused = httpx.Response(429, json={"error": {"code": "1005", "message": "quota exhausted"}})
    with http(lambda request: refused, monkeypatch):
        result = ask(source, owner)

    assert result.status == 200
    coding_plan.assert_awaited_once()
    assert "used up" in result.response_headers[zai.ROUTE_NOTICE]
    # Skipped until a fresh balance read says otherwise.
    assert zai_start.start_plan_auth(owner, "glm-5.4") is None


def test_a_refused_sign_in_is_marked_expired_and_an_expired_one_is_not_tried(pool, monkeypatch):
    owner, source, coding_plan = pool
    linked(owner, balance_payload())
    with http(lambda request: httpx.Response(401, json={"error": {"message": "bad token"}}), monkeypatch):
        result = ask(source, owner)
    assert "expired" in result.response_headers[zai.ROUTE_NOTICE]
    assert zai_start.link(owner)["expired"]

    coding_plan.reset_mock()
    with http(lambda request: pytest.fail("the Start Plan was tried"), monkeypatch):
        result = ask(source, owner)
    assert result.status == 200 and zai.ROUTE_NOTICE not in result.response_headers
    coding_plan.assert_awaited_once()


def test_a_claim_sends_the_captcha_proof_and_records_already_and_failed(fresh_db, monkeypatch):
    uid = user()
    linked(uid)
    zai_start._upsert_promo({"plan_id": "weekend-5-4", "name": "Weekend", "source": "touch"}, time.time())

    async def scene():
        return {"region": "sgp", "prefix": "p", "scene_id": "s"}

    monkeypatch.setattr(zai_start, "captcha_config", scene)
    answers = {"claim": httpx.Response(200, json={"code": 1003, "msg": "already claimed",
                                                  "data": {"message": "You already claimed this."}}),
               "balance": httpx.Response(200, json={"code": 0, "data": balance_payload()})}
    with http(lambda request: answers["claim" if "claim" in request.url.path else "balance"], monkeypatch) as routed:
        result = run(zai_start.claim(uid, "weekend-5-4", "proof-1"))
    assert (result["ok"], result["status"]) == (True, "already")
    (claim,) = [r for r in routed.requests if "claim" in r.url.path]
    assert claim.headers["x-aliyun-captcha-verify-param"] == "proof-1"
    assert claim.headers["x-aliyun-captcha-verify-region"] == "sgp"
    assert json.loads(claim.content) == {"plan_id": "weekend-5-4"}
    assert zai_start.claims(uid)["weekend-5-4"]["status"] == "already"

    answers["claim"] = httpx.Response(200, json={"code": 1006, "msg": "x", "data": {"message": "All claimed for today."}})
    with http(lambda request: answers["claim"], monkeypatch):
        result = run(zai_start.claim(uid, "weekend-5-4", "proof-2"))
    assert (result["ok"], result["status"], result["message"]) == (False, "failed", "All claimed for today.")
    assert zai_start.open_promos(uid) == []


def test_promos_are_announced_once_and_only_to_users_with_their_own_zai_key(fresh_db):
    keyed, keyless = user("keyed@z.test"), user("keyless@z.test")
    account("zai", keyed, {"api_key": "zk", "region": "global", "billing": fresh_billing(plan_type="pro")})
    zai_start._upsert_promo({"plan_id": "weekend-5-4", "name": "Weekend Build", "source": "touch",
                             "entitlements": [{"model": "GLM-5.4", "tokens": 100_000_000, "period": "once"}]}, time.time())

    zai_start.announce(keyed)
    zai_start.announce(keyless)
    zai_start.announce(keyed)

    (shown,) = notices.list_open(keyed)
    assert shown["url"] == "/zai/start?plan=weekend-5-4" and "100M GLM-5.4" in shown["body"]
    assert notices.list_open(keyless) == []
    zai_start._record(keyed, "weekend-5-4", "claimed")
    assert zai_start.open_promos(keyed) == []


def test_the_check_keeps_promos_and_reopens_a_sold_out_one_in_a_new_batch(fresh_db, monkeypatch):
    uid = user()
    offers = {"campaigns": [{"plan_id": "weekend-5-4", "name": "weekend-5-4", "source": "touch", "entitlements": []}]}

    async def configs(*a, **k):
        return {"captcha": {"enabled": True, "region": "sgp", "prefix": "p", "sceneId": "s"},
                "startPlanPreview": {"planId": "zcode-v3-start-plan", "name": "Start Plan",
                                     "entitlements": [{"showName": "GLM-5.3", "grantUnits": 3_000_000, "period": "daily"}]}}

    async def campaigns(*a, **k):
        return offers["campaigns"]

    async def version():
        return "4.1.2"

    monkeypatch.setattr(zcode, "client_configs", configs)
    monkeypatch.setattr(zcode, "campaigns", campaigns)
    monkeypatch.setattr(zcode, "refresh_version", version)

    run(zai_start.check())
    assert {p["plan_id"] for p in zai_start.promos()} == {"weekend-5-4", "zcode-v3-start-plan"}
    assert run(zai_start.captcha_config())["scene_id"] == "s"

    zai_start._record(uid, "weekend-5-4", "failed", "sold out")
    offers["campaigns"] = []
    run(zai_start.check())
    assert {p["plan_id"] for p in zai_start.promos()} == {"zcode-v3-start-plan"}
    assert "weekend-5-4" in zai_start.claims(uid)

    offers["campaigns"] = [{"plan_id": "weekend-5-4", "name": "weekend-5-4", "source": "touch", "entitlements": []}]
    run(zai_start.check())
    assert "weekend-5-4" not in zai_start.claims(uid)  # a new batch: may try again


def test_the_usage_meter_shows_the_start_plan_above_the_coding_plan(fresh_db):
    uid = user()
    linked(uid, balance_payload(remaining=25_000_000))
    row = pool_badge._start_window(uid, "glm-5.4")
    assert (row["label"], row["percent"], row["detail"]) == ("Start", 75, "25M of 100M free tokens left")
    assert pool_badge._start_window(uid, "glm-5.3") is None


def test_start_plan_only_models_are_listed_only_to_users_with_tokens_for_them(fresh_db, monkeypatch):
    holder, other = user("holder@z.test"), user("other@z.test")
    linked(holder, balance_payload())
    monkeypatch.setattr(zai, "_upstream_ids", frozenset({"glm-5.3", "glm-5.3-flash", "glm-5-turbo"}))
    names = ["glm-5.3", "glm-5.3-flash", "glm-5-turbo", "glm-5.4"]
    assert zai.listable_models(names, other) == names  # GLM-5.4 is on every Coding Plan
    monkeypatch.setattr(zai, "START_PLAN_MODELS", ("glm-5.4",))
    monkeypatch.setattr(zai, "ZAI_MODELS", names[:3])
    assert zai.listable_models(names, holder) == names
    assert zai.listable_models(names, other) == names[:3]
    monkeypatch.setattr(zai, "_upstream_ids", frozenset(names))  # the Coding Plan lists it too
    assert zai.listable_models(names, other) == names


def test_a_dated_issue_of_the_standing_offer_counts_as_claimed(fresh_db):
    uid = user()
    zai_start._upsert_promo({"plan_id": "zcode-v3-start-plan", "name": "Start Plan", "source": "config"}, time.time())
    payload = balance_payload()
    payload["plans"][0]["plan_id"] = "zcode-v3-start-plan-0817"
    linked(uid, payload)
    zai_start._mark_owned_claims(uid, zcode.parse_balance(payload))
    assert zai_start.claims(uid)["zcode-v3-start-plan"]["status"] == "already"
    assert zai_start.open_promos(uid) == []


def test_opening_the_walkthrough_keeps_what_the_account_can_claim(fresh_db, monkeypatch):
    uid = user()
    linked(uid)
    monkeypatch.setattr(zai_start, "_discovered", {})
    preview = {"code": 0, "data": {"plans": [{"plan_id": "weekend-5-4", "name": "Weekend Build", "priority": 5,
                                              "entitlements": [{"show_name": "GLM-5.4", "grant_units": 100_000_000}]}]}}
    answers = {"preview": httpx.Response(200, json=preview),
               "touch": httpx.Response(200, json={"code": 0, "data": {"deliveries": []}})}
    with http(lambda request: answers["preview" if "preview" in request.url.path else "touch"], monkeypatch):
        run(zai_start.discover(uid))
    (promo,) = zai_start.open_promos(uid)
    assert promo["plan_id"] == "weekend-5-4" and zai_start.summary(promo) == "100M GLM-5.4 tokens"


def test_link_polls_past_the_rate_limit_wait_without_asking_zcode(fresh_db, monkeypatch):
    uid = user()
    monkeypatch.setattr(limiter, "allow", lambda key, limit, window: key != f"zai-start-poll:{uid}")
    monkeypatch.setattr(zcode, "poll_flow", AsyncMock())
    logins.put(uid, zai_start.PROVIDER, {"flow_id": "f1", "poll_token": "p1", "interval": 5, "expires_at": time.time() + 600})
    with web_client() as web:
        sign_in(web, uid)
        answer = web.post("/zai/start/link/poll", json={})
    assert answer.status_code == 429 and answer.json()["pending"] is True
    zcode.poll_flow.assert_not_awaited()


def test_a_notice_link_must_stay_on_this_site(fresh_db):
    uid = user()
    with pytest.raises(ValueError):
        notices.post(uid, "k", title="t", url="https://elsewhere.test/")
    with pytest.raises(ValueError):
        notices.post(uid, "k", title="t", url="//elsewhere.test/")
    assert notices.post(uid, "k", title="t", url="/zai/start")["url"] == "/zai/start"


def test_zai_balance_403_keeps_the_account_linked(fresh_db, monkeypatch):
    owner = user()
    linked(owner, balance_payload())
    with http(lambda request: httpx.Response(403, json={"message": "Temporarily refused"}), monkeypatch):
        snapshot = run(zai_start.refresh_balance(owner, force=True))
    assert snapshot["buckets"]
    assert not zai_start.link(owner)["expired"]


def test_a_generic_403_skips_the_start_plan_without_expiring_the_sign_in(pool, monkeypatch):
    owner, source, coding_plan = pool
    linked(owner, balance_payload())
    with http(lambda request: httpx.Response(403, json={"error": {"message": "Forbidden"}}), monkeypatch):
        result = ask(source, owner)
    assert result.status == 200
    coding_plan.assert_awaited_once()
    assert not zai_start.link(owner)["expired"]
    assert zai_start.start_plan_auth(owner, "glm-5.4") is None
