"""RouterPlus sign-in, personal catalogs and OpenAI-compatible routing."""
import asyncio
import base64
import hashlib
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app import accounts, context_meter, db, proxy, stats
from app.plan_usage import catalog
from app.config import settings
from app.providers import logins
from app.sources import keyed, routerplus
from app.web.deps import _pool_flash
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import quick_user

from ._support import completion, delta, events, sse_response

KEY = "tm_vk_" + "faded001" * 6
MODELS = "https://api.routerplus.com/v1/models?output_modalities=text"
EXCHANGE = "https://api.routerplus.com/api/v1/auth/keys"
CHAT = "https://api.routerplus.com/v1/chat/completions"
START = "/sources/routerplus/start"


@pytest.fixture
def linked_browser(fresh_db, monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://testserver")
    monkeypatch.setattr(context_meter, "_WINDOW_CACHE", {})
    uid = quick_user()
    with web_client() as web:
        sign_in(web, uid)
        yield web, uid
    _pool_flash.pop(uid, None)


def _start(web, **fields):
    url = web.post(START, data=fields).json()["url"]
    parsed = urlsplit(url)
    assert (parsed.scheme, parsed.netloc, parsed.path) == ("https", "app.routerplus.com", "/auth")
    return {k: v[0] for k, v in parse_qs(parsed.query).items()}


def test_routerplus_pkce_returns_a_private_key_once(linked_browser, upstream):
    web, uid = linked_browser
    query = _start(web)
    login = logins.get(uid, "routerplus")
    callback = query["callback_url"]
    assert callback == "https://testserver/sources/routerplus/callback?state=" + login["state"]
    assert query["code_challenge_method"] == "S256"
    assert query["code_challenge"] == base64.urlsafe_b64encode(hashlib.sha256(login["verifier"].encode()).digest()).decode().rstrip("=")
    assert login["verifier"] not in str(query)
    upstream.on("POST", EXCHANGE, httpx.Response(200, json={"key": KEY, "user_id": "other@core.test"}))
    upstream.on("GET", MODELS, httpx.Response(200, json={"data": []}))
    result = web.get(callback + "&code=once", follow_redirects=False)
    assert result.status_code == 303 and result.headers["location"] == "/sources"
    assert _pool_flash[uid][0] == "ok" and KEY not in str(_pool_flash[uid])
    row = db.fetchone("SELECT * FROM credentials WHERE donated_by=?", (uid,))
    assert row["secret"] != KEY and accounts.cred_secret(row) == KEY
    assert logins.get(uid, "routerplus") is None
    web.get(callback + "&code=once", follow_redirects=False)
    assert upstream.sent(EXCHANGE) == [{"code": "once", "code_verifier": login["verifier"],
                                         "code_challenge_method": "S256", "redirect_uri": callback}]


def test_routerplus_requires_the_same_session_and_current_state(linked_browser, upstream):
    web, uid = linked_browser
    previous = _start(web)["callback_url"]
    callback = _start(web)["callback_url"]
    for url in (previous, callback + "x", callback + "%C3%A9"):
        web.get(url + "&code=fake", follow_redirects=False)
    sign_in(web, uid)  # Another session, same user.
    web.get(callback + "&code=fake", follow_redirects=False)
    assert not upstream.requests and logins.get(uid, "routerplus")["callback_url"] == callback
    assert not db.fetchone("SELECT id FROM credentials")


@pytest.mark.parametrize("status,reply", [(404, {"error": {"message": KEY}}), (200, {"key": "not-an-inference-key"}),
                                          (200, [KEY])])
def test_routerplus_exchange_failure_never_saves_or_echoes_the_reply(linked_browser, upstream, status, reply):
    web, uid = linked_browser
    callback = _start(web)["callback_url"]
    upstream.on("POST", EXCHANGE, httpx.Response(status, json=reply))
    web.get(callback + "&code=once", follow_redirects=False)
    kind, message, provider = _pool_flash[uid]
    assert (kind, provider) == ("err", "routerplus") and KEY not in message
    assert not db.fetchone("SELECT id FROM credentials")


def test_routerplus_disabled_mid_login_cannot_issue_a_key(linked_browser, upstream):
    web, uid = linked_browser
    callback = _start(web)["callback_url"]
    db.execute("UPDATE sources SET enabled=0 WHERE type='routerplus'")
    web.get(callback + "&code=once", follow_redirects=False)
    assert web.post(START).json()["url"].startswith("/sources")
    assert not upstream.requests and _pool_flash[uid][0] == "err"


def test_routerplus_http_non_loopback_offers_only_key_entry(linked_browser, monkeypatch):
    web, uid = linked_browser
    monkeypatch.setattr(settings, "public_base_url", "http://example.org")
    assert web.post(START).json()["url"].startswith("/sources")
    assert logins.get(uid, "routerplus") is None


def test_routerplus_authorization_replaced_during_key_check_is_not_saved(linked_browser, upstream):
    web, uid = linked_browser
    callback = _start(web)["callback_url"]

    def replace(request):
        logins.put(uid, "routerplus", {"state": "new"})
        return httpx.Response(200, json={"data": []})

    upstream.on("POST", EXCHANGE, httpx.Response(200, json={"key": KEY}))
    upstream.on("GET", MODELS, replace)
    web.get(callback + "&code=old", follow_redirects=False)
    assert logins.get(uid, "routerplus")["state"] == "new"
    assert not db.fetchone("SELECT id FROM credentials")


def test_routerplus_relink_does_not_transfer_a_retired_accounts_history(linked_browser, upstream):
    web, uid = linked_browser
    upstream.on("GET", MODELS, httpx.Response(200, json={"data": []}))
    add = "/sources/keys/routerplus/add"
    web.post(add, data={"api_key": KEY}, follow_redirects=False)
    old = db.fetchone("SELECT id FROM credentials WHERE donated_by=?", (uid,))["id"]
    web.post(f"/sources/keys/routerplus/{old}/revoke", follow_redirects=False)
    other = quick_user("second@core.test")
    sign_in(web, other)
    web.post(add, data={"api_key": KEY}, follow_redirects=False)
    assert db.fetchone("SELECT donated_by FROM credentials WHERE id=?", (old,))["donated_by"] == uid
    assert db.fetchone("SELECT donated_by FROM credentials WHERE disabled=0")["donated_by"] == other


def test_routerplus_price_cards_use_native_units_alongside_token_prices(fresh_db):
    db.save_model_price("routerplus", "text-model", 300_000, 6000, 1_200_000, None, origin="routerplus")
    card = [{"unit": "second", "billable": "output_video", "cost_usd": "0.02", "variant": "720p"}]
    saved = {"synced_at": db.now(), "models": {"video-model": card}}
    db.execute("INSERT INTO schema_meta(key,value) VALUES('routerplus_price_cards',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
               (json.dumps(saved),))
    try:
        text, video = stats.pricing_views()
    finally:
        db.execute("DELETE FROM schema_meta WHERE key='routerplus_price_cards'")
    assert text["origin_label"] == video["origin_label"] == "RouterPlus"
    assert (text["input_usd"], text["cached_usd"], text["output_usd"]) == ("$0.3", "$0.006", "$1.2")
    assert video["unit_rates"] == card and "output_usd" not in video


def test_routerplus_key_lists_only_its_models_and_streams_through_v1(linked_browser, upstream):
    web, uid = linked_browser
    mid = routerplus.PASS_MODEL
    upstream.on("GET", MODELS, httpx.Response(200, json={"data": [{"id": mid}]}))
    upstream.on("GET", "https://app.routerplus.com/api/models.json", httpx.Response(200, json={"models": [
        {"id": mid, "context_length": 1048576}, {"id": "not-in-this-key", "context_length": 40000}]}))
    upstream.on("GET", "https://api.routerplus.com/v1/usage", httpx.Response(200, json={"balance_usd": 0}))
    upstream.on("POST", CHAT, sse_response(delta("ok"), {"choices": [], "usage": {
        "prompt_tokens": 500, "completion_tokens": 25, "prompt_tokens_details": {"cached_tokens": 125}, "cost": 0.002}}))
    web.post("/sources/keys/routerplus/add", data={"api_key": KEY}, follow_redirects=False)
    assert _pool_flash[uid][0] == "ok"
    web.headers["authorization"] = "Bearer " + accounts.create_api_key(uid, "test")
    assert [m["id"] for m in web.get("/v1/models").json()["data"]] == ["routerplus/" + mid]
    assert context_meter.window_for("routerplus/" + mid, "routerplus") == 1048576
    assert "authorization" not in upstream.headers("/api/models.json", "GET")[0]
    assert all(h["authorization"] == "Bearer " + KEY for h in upstream.headers(MODELS, "GET"))
    got = web.post("/v1/chat/completions", json={"model": "routerplus/" + mid, "stream": True,
                                               "messages": [{"role": "user", "content": "hi"}]})
    assert got.status_code == 200 and got.content.endswith(b"data: [DONE]\n\n")
    assert upstream.sent(CHAT)[0]["model"] == mid and upstream.headers(CHAT)[0]["authorization"] == "Bearer " + KEY
    (event,) = events()
    assert (event["model"], event["reported_cost_micros"], event["cached_tokens"]) == (mid, 2000, 125)
    cred = db.fetchone("SELECT * FROM credentials WHERE id=?", (event["credential_id"],))
    assert asyncio.run(keyed.refresh_balance(keyed.preset("routerplus"), cred))["amount"] == 0
    web.headers["authorization"] = "Bearer " + accounts.create_api_key(quick_user("other@core.test"), "test")
    assert web.get("/v1/models").json()["data"] == []
    assert KEY not in proxy.scrub_secrets("Rejected " + KEY)


def test_routerplus_zero_debit_requires_a_confirmed_pass_and_eligible_charge(linked_browser, upstream):
    web, uid = linked_browser
    upstream.on("GET", MODELS, httpx.Response(200, json={"data": []}))
    web.post("/sources/keys/routerplus/add", data={"api_key": KEY}, follow_redirects=False)
    cred = db.fetchone("SELECT id FROM credentials WHERE donated_by=?", (uid,))["id"]
    mid = routerplus.PASS_MODEL

    def record(model=mid, **fields):
        use = proxy.usage_from_obj({"usage": {"prompt_tokens": 1002, "cost": 0, **fields}})
        db.record_usage(uid, None, cred, model, use, provider="routerplus")

    record()  # No subscription selected.
    catalog.ensure_seed()
    plan = db.fetchone("SELECT id FROM sub_plans WHERE provider='routerplus' AND tier='pass'")
    assert web.post(f"/plans/account/{cred}", json={"plan_id": plan["id"]}).status_code == 200
    record("deepseek/deepseek-v4.1-flash-1017")
    record(billing_source="byok")
    record(cost="0.0000001")
    record(cost=None)
    record(cost=0.03)
    record()
    assert [r["source_type"] for r in events()] == ["routerplus:paid"] * 6 + ["routerplus:subscription"]
    assert events()[-1]["reported_cost_micros"] == 300  # RouterPlus rounds down, not up.
    assert web.post(f"/plans/account/{cred}", json={"plan_id": None}).status_code == 200
    record()
    assert events()[-1]["source_type"] == "routerplus:paid"
    summary = web.get("/usage.json?provider=routerplus&billing=sub").json()["summary"]
    assert (summary["requests"], summary["subscription_cost"], summary["paid_cost"]) == (1, 300, 0)


@pytest.mark.parametrize("use_oauth,tier,monthly", [(True, "pass_plus", 10), (False, "pass_max", 50)])
def test_routerplus_usage_and_plans_agree_across_prepaid_fallback(linked_browser, upstream, use_oauth, tier, monthly):
    web, uid = linked_browser
    catalog.ensure_seed()
    assert [(p["price"], p["allowance"]) for p in routerplus.pass_options()] == [(5, 125), (10, 260), (50, 1500)]
    upstream.on("GET", MODELS, httpx.Response(200, json={"data": [{"id": routerplus.PASS_MODEL}]}))
    if use_oauth:
        upstream.on("POST", EXCHANGE, httpx.Response(200, json={"key": KEY}))
        callback = _start(web, pass_tier=tier)["callback_url"]
        web.get(callback + "&code=once", follow_redirects=False)
    else:
        web.post("/sources/keys/routerplus/add", data={"api_key": KEY, "pass_tier": tier}, follow_redirects=False)
    assert _pool_flash[uid][0] == "ok"
    web.headers["authorization"] = "Bearer " + accounts.create_api_key(uid, "test")
    tokens = {"prompt_tokens": 1_000_000, "prompt_tokens_details": {"cached_tokens": 500_000},
              "completion_tokens": 100_000, "completion_tokens_details": {"reasoning_tokens": 25_000}}
    upstream.on("POST", CHAT, sse_response(delta("ok"), {"choices": [], "usage": {**tokens, "cost": 0}}),
                httpx.Response(200, json=completion(usage={**tokens, "cost": 0.0364})))
    for stream in (True, False):
        result = web.post("/v1/chat/completions", json={"model": "routerplus/" + routerplus.PASS_MODEL,
                          "stream": stream, "messages": [{"role": "user", "content": "hello"}]})
        assert result.status_code == 200
    # A later catalog update cannot turn either request into a marketplace estimate.
    db.save_model_price("routerplus", routerplus.PASS_MODEL, 140_000, 6000, 220_000, None, origin="routerplus")
    usage = web.get("/usage.json?provider=routerplus").json()
    assert usage["provider_options"] == [{"id": "routerplus", "name": "RouterPlus"}]
    assert (usage["summary"]["subscription_cost"], usage["summary"]["paid_cost"]) == (273_000, 36_400)
    only = web.get("/usage.json?provider=routerplus&billing=sub").json()
    assert only["summary"]["tokens"] == 1_100_000 and len(only["recent"]) == 1
    (account,) = web.get("/plans.json").json()["accounts"]
    assert account["plan"]["monthly_usd"] == monthly and account["month"]["realized_usd"] == 0.273
    totals = web.get(f"/plans/account/{account['id']}").json()["usage"]["totals"]
    assert (totals["cost_usd"], totals["requests"], totals["cache_read"], totals["output"], totals["reasoning"]) == (
        0.273, 1, 500_000, 100_000, 25_000)
