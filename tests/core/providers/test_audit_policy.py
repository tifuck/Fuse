"""Routing settings cannot change what owners lend."""
import asyncio
import json
import time

import httpx

from app import api, chat_runs, db, endpoints
from app.sources import nanogpt, pool_policy
from tests.core.auth._support import sign_in, web_client
from tests.core.helpers import quick_user

from ._support import completion
from .test_endpoints import _create, on, people
from .test_nanogpt import _link, nano


def test_nanogpt_sharing_and_routing_preserve_each_other(fresh_db):
    owner = quick_user()
    legacy = {"providers": {"x": ["host"]}, "routing": {"sort": "quality"}}
    db.execute("UPDATE users SET pool_prefs=? WHERE id=?", (json.dumps({"nanogpt": {"models": legacy}}), owner))
    rule = {"models": ["nanogpt/x"]}
    pool_policy.set_lending(owner, "nanogpt", rule, {})
    assert nanogpt.model_prefs(owner)["providers"] == legacy["providers"]
    assert nanogpt.model_prefs(owner)["routing"]["sort"] == "quality"

    nanogpt.set_routing(owner, floor="fp16")
    nanogpt.set_model_providers(owner, "x", ["second"])
    assert pool_policy.user_lending(owner, "nanogpt")["rule"]["models"] == ("nanogpt/x",)
    pool_policy.set_lending(owner, "nanogpt", {}, {})
    assert nanogpt.model_prefs(owner)["providers"] == {"x": ["second"]}
    assert nanogpt.model_prefs(owner)["routing"]["min_precision"] == "fp16"


def test_nanogpt_router_keeps_its_own_prefix_after_routing(nano, upstream):
    _, sid, (uid, _, _) = nano
    _link(sid, uid, "test-router-key", allows_balance=False)
    slug = "nanogpt/coding-router"
    nanogpt._catalog = (time.time(), nanogpt.parse_catalog({"data": [{"id": slug, "subscription": {"included": True}}]}))
    upstream.on("POST", "/v1/chat/completions", httpx.Response(200, json=completion()))
    body = {"model": nanogpt.public_id(slug), "messages": [{"role": "user", "content": "hi"}]}
    *_, result = asyncio.run(api.invoke_chat(chat_runs.internal_request(uid), {"id": uid}, body))
    assert result.status == 200
    assert upstream.sent("/chat/completions")[0]["model"] == slug


def test_malformed_endpoint_limits_cannot_clear_saved_terms(people):
    owner, _, _ = people
    sid = _create(owner)
    path = f"/sources/endpoints/{sid}/terms"
    with web_client() as web:
        sign_in(web, owner["id"])
        terms = {"cap_person": "1k", "cap_total": "2M", "models": ["ep/alice-gpu/qwen3"]}
        assert web.post(path, json=terms).status_code == 200
        for raw in (b'{', b'[]', b'{}', b'{"limit": "1k"}', b'{"cap_person": false}'):
            assert web.post(path, content=raw, headers={"Content-Type": "application/json"}).status_code == 400
        assert endpoints.page(owner)["own"][0]["terms"] == terms


def test_partial_endpoint_limits_preserve_omissions_and_allow_explicit_clears(people):
    owner, _, _ = people
    sid = _create(owner)
    path = f"/sources/endpoints/{sid}/terms"
    models = ["ep/alice-gpu/qwen3"]
    endpoints.set_terms(owner, sid, "1k", "2M", models)
    with web_client() as web:
        sign_in(web, owner["id"])
        assert web.post(path, json={"cap_person": "3k"}).status_code == 200
        assert endpoints.page(owner)["own"][0]["terms"] == {"cap_person": "3k", "cap_total": "2M", "models": models}
        assert web.post(path, json={"cap_person": "", "models": []}).status_code == 400
        assert web.post(path, json={"cap_total": ""}).status_code == 200
        assert endpoints.page(owner)["own"][0]["terms"] == {"cap_person": "3k", "cap_total": "", "models": models}
        assert web.post(path, json={"models": None}).status_code == 200
        assert endpoints.page(owner)["own"][0]["terms"] == {"cap_person": "3k", "cap_total": "", "models": []}
