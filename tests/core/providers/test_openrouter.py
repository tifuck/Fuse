"""OpenRouter: per-account only. Listing and routing follow the caller's own
key and toggles (free SKUs, paid all/allowlist), calls bill the caller's key,
bare pool ids point at the explicit SKU, payload translation, and a rejected
key is disabled only on a confirmed second strike of the key that failed.
"""
import asyncio
import time

import httpx
import pytest

import app.sources as sources
from app import db
from app.sources import openrouter, pool_pick

from tests.core.helpers import quick_user

from ._support import completion, cred_row, key

CATALOG = {"data": [
    {"id": "meta/llama:free", "name": "Llama (free)", "pricing": {"prompt": "0", "completion": "0"},
     "architecture": {"input_modalities": ["text"], "output_modalities": ["text"]}},
    {"id": "anthropic/claude-x", "pricing": {"prompt": "0.000003", "completion": "0.000015"},
     "architecture": {"input_modalities": ["text", "image"]}},
    {"id": "z-ai/glm-5.3", "pricing": {"prompt": "0.000001", "completion": "0.000002"},
     "reasoning": {"supported_efforts": ["low", "high"], "mandatory": True}},
    {"id": "z-ai/glm-5.3", "pricing": {"prompt": "0.000001", "completion": "0.000002"},
     "reasoning": {"supported_efforts": ["low", "high"], "mandatory": True}},
    {"id": "a/image-gen", "architecture": {"output_modalities": ["image"]}},
    {"id": "a/variant:extended", "pricing": {}},
    {"id": "openrouter/auto", "pricing": {}},
]}
FREE, CLAUDE, GLM = "openrouter/meta/llama:free", "openrouter/anthropic/claude-x", "openrouter/z-ai/glm-5.3"


@pytest.fixture
def setup(fresh_db, upstream):
    upstream.on("GET", "openrouter.ai/api/v1/models", httpx.Response(200, json=CATALOG))
    sid = openrouter.ensure_openrouter_source()
    users = [quick_user(f"u{i}@core.test") for i in range(3)]
    return sid, users


def _link(sid, uid, secret):
    return key(sid, secret, owner=uid, extra={"role": "user", "api_key": secret})


def _listed(uid):
    return asyncio.run(sources.models_union(user_id=uid))


def _chat(sid, uid, body, session_id=None):
    src = openrouter.OpenRouterSource({"id": sid, "name": "OpenRouter"}, {}, [])
    return asyncio.run(src.chat({"messages": [{"role": "user", "content": "x"}], **body}, user_id=uid,
                                session_id=session_id))


def test_the_catalog_keeps_text_models_once_with_their_lane(setup):
    catalog = asyncio.run(openrouter.fetch_catalog())
    assert catalog["free_ids"] == ["meta/llama:free"]
    assert catalog["paid_ids"] == ["anthropic/claude-x", "z-ai/glm-5.3"]
    assert catalog["by_id"]["anthropic/claude-x"]["image"] is True


def test_listing_follows_each_users_own_key_and_toggles(setup):
    sid, (keyless, alice, bob) = setup
    _link(sid, alice, "sk-or-alice-key")
    _link(sid, bob, "sk-or-bob-key-1")

    assert _listed(keyless) == []
    assert _listed(alice) == [FREE, CLAUDE, GLM]  # paid default: all

    openrouter.set_free_models(alice, False)
    openrouter.set_paid_models_enabled(alice, ["z-ai/glm-5.3"])
    sources.invalidate_model_cache("openrouter")
    assert _listed(alice) == [GLM]
    # The cache is per account: bob's list is his own, not alice's.
    assert _listed(bob) == [FREE, CLAUDE, GLM]


def test_resolve_and_denials_obey_the_callers_own_enablement(setup):
    sid, (keyless, alice, _bob) = setup
    _link(sid, alice, "sk-or-alice-key")
    resolve = lambda model, uid: asyncio.run(openrouter.resolve(model, uid))

    assert resolve(CLAUDE, alice) == ("anthropic/claude-x", False)
    assert resolve("anthropic/claude-x", alice) == ("anthropic/claude-x", False)  # exact upstream id too
    assert resolve(FREE, alice) == ("meta/llama:free", True)
    assert resolve(CLAUDE, keyless) is None
    assert openrouter.denied_reason(CLAUDE, keyless) == "Connect an OpenRouter API key to use OpenRouter models."

    openrouter.set_free_models(alice, False)
    openrouter.set_paid_models_all(alice, False)
    assert resolve(FREE, alice) is None and resolve(CLAUDE, alice) is None
    assert openrouter.denied_reason(FREE, alice) == "Free OpenRouter models are turned off for this account."
    assert openrouter.denied_reason(CLAUDE, alice).startswith("That paid OpenRouter model is not enabled")
    assert openrouter.set_paid_model(alice, "anthropic/claude-x", True)
    assert resolve(CLAUDE, alice) == ("anthropic/claude-x", False)


def test_a_bare_pool_id_never_runs_on_a_personal_key_and_points_at_the_sku(setup):
    sid, (_k, alice, _b) = setup
    _link(sid, alice, "sk-or-alice-key")
    assert asyncio.run(sources.pick("glm-5.3", user_id=alice)) is None
    assert openrouter.denied_reason("glm-5.3", alice) == (
        "glm-5.3 runs on its subscription pool, which is not connected for your account. "
        "With an OpenRouter key, pick openrouter/z-ai/glm-5.3 instead.")


def test_a_call_bills_the_callers_own_key_with_the_translated_payload(setup, upstream):
    sid, (_k, alice, bob) = setup
    _link(sid, alice, "sk-or-alice-key")
    _link(sid, bob, "sk-or-bob-key-1")
    openrouter.set_privacy(alice, data_collection_deny=True, zdr=True)
    openrouter.set_model_providers(alice, "anthropic/claude-x", ["anthropic", "bedrock"])
    upstream.on("POST", "/chat/completions", httpx.Response(200, json=completion()))

    result = _chat(sid, alice, {"model": CLAUDE, "reasoning_effort": "high", "prompt_cache_key": "raw-thread",
                                "models": ["x"]}, session_id="fx:scoped")
    _chat(sid, alice, {"model": FREE, "provider": {"only": ["mine"]}})

    assert result.status == 200
    (h1, h2) = upstream.headers("/chat/completions")
    assert h1["authorization"] == h2["authorization"] == "Bearer sk-or-alice-key"
    claude, free = upstream.sent("/chat/completions")
    assert claude["model"] == "anthropic/claude-x" and "models" not in claude
    assert claude["reasoning"] == {"effort": "high"} and "reasoning_effort" not in claude
    # The scoped id replaces the raw client key everywhere it could route on.
    assert claude["session_id"] == claude["prompt_cache_key"] == "fx:scoped"
    assert claude["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert claude["provider"] == {"only": ["anthropic", "bedrock"], "data_collection": "deny", "zdr": True,
                                  "allow_fallbacks": True}
    # The caller's own provider object wins; a free SKU is always capped at $0.
    assert free["provider"]["only"] == ["mine"] and free["provider"]["max_price"] == {"prompt": 0, "completion": 0}
    assert "cache_control" not in free
    # A paid request without an output cap gets one, so OpenRouter's up-front
    # cost estimate fits a small balance; a free one costs nothing to hold.
    assert claude["max_tokens"] == openrouter.DEFAULT_MAX_TOKENS and "max_tokens" not in free


def test_the_precision_floor_filters_quantizations_and_keeps_unpublished_ones_unless_skipped(setup, upstream):
    sid, (_k, alice, _b) = setup
    _link(sid, alice, "sk-or-alice-key")
    upstream.on("POST", "/chat/completions", httpx.Response(200, json=completion()))
    _chat(sid, alice, {"model": GLM})
    openrouter.set_precision(alice, floor="fp8", allow_unknown=True)
    _chat(sid, alice, {"model": GLM})
    openrouter.set_precision(alice, floor="fp16", allow_unknown=False)
    _chat(sid, alice, {"model": GLM})

    off, fp8, strict = (body["provider"] for body in upstream.sent("/chat/completions"))
    assert "quantizations" not in off
    assert fp8["quantizations"] == ["fp8", "fp16", "bf16", "fp32", "unknown"]
    assert strict["quantizations"] == ["fp16", "bf16", "fp32"]
    prefs = openrouter.provider_prefs(alice)
    assert not openrouter.precision_ok("fp8", prefs) and openrouter.precision_ok("bf16", prefs)
    assert not openrouter.precision_ok("", prefs)
    assert openrouter.precision_ok("mxfp8", {"min_precision": "fp8"}) and not openrouter.precision_ok("nvfp4", {"min_precision": "fp8"})


def test_sources_saves_the_floor_and_marks_the_providers_it_skips(setup, upstream):
    from app.config import ROOT
    from tests.core.auth._support import sign_in, web_client

    sid, (_k, alice, _b) = setup
    _link(sid, alice, "sk-or-alice-key")
    asyncio.run(openrouter.fetch_catalog())
    price = {"prompt": "0.000001", "completion": "0.000002"}
    endpoints = [{"provider_name": name, "tag": name.lower(), "quantization": q, "pricing": price}
                 for name, q in (("Cheap", "fp4"), ("Full", "bf16"), ("Closed", "unknown"))]
    # One host, two endpoints: the cheap fp4 one is skipped, so its bf16 one leads.
    endpoints += [{"provider_name": "Mixed", "tag": "mixed/fp4", "quantization": "fp4", "pricing": price},
                  {"provider_name": "Mixed", "tag": "mixed", "quantization": "bf16",
                   "pricing": {"prompt": "0.000005", "completion": "0.000006"}}]
    upstream.routes.insert(0, ("GET", "/endpoints", [httpx.Response(200, json={"data": {"endpoints": endpoints}})]))
    upstream.on("GET", "openrouter.ai/api/v1/providers", httpx.Response(200, json={"data": []}))
    (ROOT / "data" / "desktop-releases").mkdir(parents=True, exist_ok=True)
    with web_client() as client:
        sign_in(client, alice)
        assert client.post("/sources/openrouter/settings", json={"min_precision": "int2"}).status_code == 400
        assert client.post("/sources/openrouter/settings", json={"min_precision": ["fp8"]}).status_code == 400
        state = client.post("/sources/openrouter/settings", json={"min_precision": "fp8"}).json()
        assert (state["min_precision"], state["precision_unknown"]) == ("fp8", True)
        state = client.post("/sources/openrouter/settings", json={"precision_unknown": False}).json()
        assert (state["min_precision"], state["precision_unknown"]) == ("fp8", False)
        drawer = client.get("/sources/openrouter/providers", params={"model": "z-ai/glm-5.3"}).json()
    assert {p["slug"]: p["below_floor"] for p in drawer["providers"]} == {
        "cheap": True, "full": False, "closed": True, "mixed": False}
    mixed = next(p for p in drawer["providers"] if p["slug"] == "mixed")
    assert (mixed["quantization"], mixed["input"]) == ("bf16", 5.0)
    assert openrouter.provider_prefs(alice)["min_precision"] == "fp8"


def test_the_provider_order_sends_a_native_sort_or_the_best_quality_order(setup, upstream):
    sid, (_k, alice, _b) = setup
    _link(sid, alice, "sk-or-alice-key")
    asyncio.run(openrouter.fetch_catalog())
    price = lambda p, c: {"prompt": p, "completion": c}
    endpoints = [
        {"provider_name": "Cheap", "tag": "cheap/fp4", "quantization": "fp4", "pricing": price("0.0000001", "0.0000002")},
        {"provider_name": "Full", "tag": "full", "quantization": "bf16", "pricing": price("0.000002", "0.000004")},
        {"provider_name": "Eight", "tag": "eight/fp8", "quantization": "fp8", "pricing": price("0.000001", "0.000002")},
        {"provider_name": "Shaky", "tag": "shaky", "quantization": "fp16", "pricing": price("0.0000005", "0.000001"),
         "uptime_last_30m": 60},
    ]
    upstream.routes.insert(0, ("GET", "/endpoints", [httpx.Response(200, json={"data": {"endpoints": endpoints}})]))
    upstream.on("GET", "openrouter.ai/api/v1/providers", httpx.Response(200, json={"data": []}))
    upstream.on("POST", "/chat/completions", httpx.Response(200, json=completion()))

    openrouter.set_sort(alice, "price")
    _chat(sid, alice, {"model": GLM})
    _chat(sid, alice, {"model": GLM, "provider": {"order": ["mine"]}})  # the caller's own ranking wins
    openrouter.set_sort(alice, "quality")
    _chat(sid, alice, {"model": GLM})
    openrouter.set_precision(alice, floor="fp8", allow_unknown=True)
    openrouter.set_model_providers(alice, "z-ai/glm-5.3", ["eight", "cheap"])
    _chat(sid, alice, {"model": GLM})

    cheapest, callers, quality, pinned = (body["provider"] for body in upstream.sent("/chat/completions"))
    assert cheapest["sort"] == "price" and "order" not in cheapest
    assert callers["order"] == ["mine"] and "sort" not in callers
    # Healthy hosts by precision, then price; a host failing 40% of requests last.
    assert quality["order"] == ["full", "eight/fp8", "cheap/fp4", "shaky"] and "sort" not in quality
    assert pinned["order"] == ["eight/fp8"] and pinned["only"] == ["eight", "cheap"]


def test_sources_saves_the_order_and_lists_providers_in_it(setup, upstream):
    from app.config import ROOT
    from tests.core.auth._support import sign_in, web_client

    sid, (_k, alice, _b) = setup
    _link(sid, alice, "sk-or-alice-key")
    asyncio.run(openrouter.fetch_catalog())
    endpoints = [{"provider_name": name, "tag": name.lower(), "quantization": "fp8",
                  "pricing": {"prompt": p, "completion": p}, "throughput_last_30m": {"p50": tps}}
                 for name, p, tps in (("Slow", "0.000001", 20), ("Quick", "0.000003", 90))]
    upstream.routes.insert(0, ("GET", "/endpoints", [httpx.Response(200, json={"data": {"endpoints": endpoints}})]))
    upstream.on("GET", "openrouter.ai/api/v1/providers", httpx.Response(200, json={"data": []}))
    (ROOT / "data" / "desktop-releases").mkdir(parents=True, exist_ok=True)
    with web_client() as client:
        sign_in(client, alice)
        assert client.post("/sources/openrouter/settings", json={"sort": "vibes"}).status_code == 400
        assert client.post("/sources/openrouter/settings", json={"sort": "throughput"}).json()["sort"] == "throughput"
        drawer = client.get("/sources/openrouter/providers", params={"model": "z-ai/glm-5.3"}).json()
    assert drawer["sort"] == "throughput"
    assert [(p["slug"], p["throughput"]) for p in drawer["providers"]] == [("quick", 90.0), ("slow", 20.0)]


def test_a_mandatory_reasoning_model_drops_a_stale_none_effort(setup, upstream):
    sid, (_k, alice, _b) = setup
    _link(sid, alice, "sk-or-alice-key")
    upstream.on("POST", "/chat/completions", httpx.Response(200, json=completion()))
    _chat(sid, alice, {"model": GLM, "reasoning_effort": "none"})
    assert "effort" not in upstream.sent("/chat/completions")[0]["reasoning"]


def test_a_rejected_key_is_disabled_only_on_a_confirmed_second_strike(setup, upstream, monkeypatch):
    sid, (_k, alice, _b) = setup
    cid = _link(sid, alice, "sk-or-alice-key")
    upstream.on("POST", "/chat/completions",
                httpx.Response(403, json={"error": {"message": "Flagged", "metadata": {
                    "flagged_input": "my prompt says invalid api key"}}}),
                httpx.Response(401, json={"error": {"message": "User not found"}}))

    moderated = _chat(sid, alice, {"model": CLAUDE})
    assert moderated.status == 403 and not cred_row(cid)["disabled"]  # the prompt is not an auth failure

    first = _chat(sid, alice, {"model": CLAUDE})
    assert first.status == 502 and first.body["error"]["message"] == "OpenRouter rejected the configured API key"
    assert not cred_row(cid)["disabled"]
    from types import SimpleNamespace

    now = pool_pick.time.time()
    monkeypatch.setattr(pool_pick, "time", SimpleNamespace(time=lambda: now + pool_pick.AUTH_RECHECK_SECONDS))
    _chat(sid, alice, {"model": CLAUDE})
    assert cred_row(cid)["disabled"]


def test_a_rejection_of_a_replaced_key_does_not_disable_its_successor(setup):
    sid, (_k, alice, _b) = setup
    cid = _link(sid, alice, "sk-or-alice-key")
    stale = cred_row(cid)["secret"]
    db.execute("UPDATE credentials SET secret=? WHERE id=?", ("other-ciphertext", cid))
    openrouter.disable_credential(cid, secret=stale)
    assert not cred_row(cid)["disabled"]


def test_leftover_site_wide_keys_are_disabled_and_never_picked(setup):
    sid, (_k, alice, _b) = setup
    glob = key(sid, "sk-or-global-key")
    assert openrouter.pick_key_for(alice, sid) is None
    openrouter.clear_global_key(sid)
    assert cred_row(glob)["disabled"]


def test_an_admin_save_that_fails_part_way_disables_no_site_key(setup, monkeypatch):
    from app.web.source_routes import admin_actions
    from tests.core.auth._support import sign_in, web_client
    from tests.core.helpers import quick_user

    sid, _users = setup
    glob = key(sid, "sk-or-global-key")
    real = openrouter.clear_global_key

    def clear_then_fail(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("save failed part way")

    monkeypatch.setattr(admin_actions.openrouter_mod, "clear_global_key", clear_then_fail)
    with web_client() as web:
        sign_in(web, quick_user("root@core.test", admin=True))
        try:
            web.post("/admin/sources/openrouter", data={"enabled": "1"}, follow_redirects=False)
        except RuntimeError:
            pass
    assert not cred_row(glob)["disabled"]


def test_routing_choices_survive_removing_the_key_and_linking_one_again(setup, upstream):
    sid, (_k, alice, _b) = setup
    upstream.on("GET", "openrouter.ai/api/v1/key", httpx.Response(200, json={"data": {"label": "k"}}))
    upstream.on("GET", "openrouter.ai/api/v1/credits", httpx.Response(403))
    cid, _err = asyncio.run(openrouter.add_user_key(sid, "sk-or-alice-key-1", alice))
    openrouter.set_privacy(alice, data_collection_deny=True, zdr=True)
    openrouter.disable_credential(cid)

    new_id, _err = asyncio.run(openrouter.add_user_key(sid, "sk-or-alice-key-2", alice))
    assert new_id != cid and openrouter.provider_prefs(alice)["zdr"] is True
    openrouter.disable_credential(new_id)
    assert asyncio.run(openrouter.add_user_key(sid, "sk-or-alice-key-1", alice))[0] == cid  # the old row again
    assert openrouter.provider_prefs(alice)["data_collection"] == "deny"


def test_the_provider_that_served_a_session_leads_its_next_requests_order(setup, upstream, monkeypatch):
    sid, (_k, alice, _b) = setup
    _link(sid, alice, "sk-or-alice-key")
    openrouter._sticky.clear()
    upstream.on("GET", "openrouter.ai/api/v1/providers", httpx.Response(200, json={"data": [
        {"name": "DeepInfra", "slug": "deepinfra"}, {"name": "Morph", "slug": "morph"}]}))
    upstream.on("POST", "/chat/completions", httpx.Response(200, json={**completion(), "provider": "DeepInfra"}))

    _chat(sid, alice, {"model": CLAUDE}, session_id="fx:one")
    _chat(sid, alice, {"model": CLAUDE}, session_id="fx:one")
    _chat(sid, alice, {"model": CLAUDE}, session_id="fx:other")
    first, again, other = upstream.sent("/chat/completions")
    assert "order" not in first["provider"] and "order" not in other["provider"]
    assert again["provider"]["order"] == ["deepinfra"] and again["provider"]["allow_fallbacks"] is True
    # A caller's own order wins; past the TTL the provider's cache is cold.
    _chat(sid, alice, {"model": CLAUDE, "provider": {"order": ["morph"]}}, session_id="fx:one")
    assert upstream.sent("/chat/completions")[-1]["provider"]["order"] == ["morph"]
    monkeypatch.setattr(openrouter, "STICKY_TTL", 0.0)
    assert openrouter.sticky_provider("fx:one") is None


def test_a_completed_stream_pins_its_provider_and_a_failed_one_does_not(setup, upstream):
    sid, (_k, alice, _b) = setup
    _link(sid, alice, "sk-or-alice-key")
    openrouter._sticky.clear()
    upstream.on("GET", "openrouter.ai/api/v1/providers", httpx.Response(200, json={"data": [
        {"name": "Morph", "slug": "morph"}]}))
    chunk = b'data: {"provider": "Morph", "choices": [{"index": 0, "delta": {"content": "hi"}}]}\n\n'
    src = openrouter.OpenRouterSource({"id": sid, "name": "OpenRouter"}, {}, [])

    sse = lambda frames: httpx.Response(200, content=frames, headers={"content-type": "text/event-stream"})
    upstream.on("POST", "/chat/completions", sse(chunk + b"data: [DONE]\n\n"),
                sse(chunk + b'data: {"error": {"code": 502, "message": "gone"}}\n\ndata: [DONE]\n\n'))

    async def run(session):
        result = await src.chat({"model": CLAUDE, "stream": True, "messages": [{"role": "user", "content": "x"}]},
                                user_id=alice, session_id=session)
        async for _ in result.stream:
            pass

    asyncio.run(run("fx:done"))
    asyncio.run(run("fx:failed"))
    assert openrouter.sticky_provider("fx:done") == "morph"
    assert openrouter.sticky_provider("fx:failed") is None


def test_a_refused_credit_hold_is_resent_with_a_smaller_cap_down_to_the_floor(setup, upstream):
    sid, (_k, alice, _b) = setup
    _link(sid, alice, "sk-or-alice-key")
    hold = httpx.Response(402, json={"error": {"code": 402, "message": "would exceed in-flight", "metadata": {
        "reason": "in_flight_budget_exhausted", "limit_source": "openrouter_in_flight_budget"}}})
    upstream.on("POST", "/chat/completions", hold, hold, httpx.Response(200, json=completion()))

    assert _chat(sid, alice, {"model": CLAUDE}).status == 200
    assert [b["max_tokens"] for b in upstream.sent("/chat/completions")] == [32768, 16384, 8192]
    # The caller's own cap is theirs: a refusal is relayed, never resent smaller.
    upstream.on("POST", "/chat/completions", hold)
    upstream.routes.reverse()
    assert _chat(sid, alice, {"model": CLAUDE, "max_tokens": 50000}).status == 402
    assert upstream.sent("/chat/completions")[-1]["max_tokens"] == 50000
    assert len(upstream.sent("/chat/completions")) == 4


def test_the_catalog_refreshes_hourly_and_a_failed_fetch_backs_off(monkeypatch):
    forced = []

    async def fake_fetch(*, force=False):
        forced.append(force)

    monkeypatch.setattr(openrouter, "fetch_catalog", fake_fetch)
    monkeypatch.setattr(openrouter, "_catalog_available", True)
    monkeypatch.setattr(openrouter, "_catalog", (time.time() - 3500, {}))
    asyncio.run(openrouter.refresh_due())
    assert forced == []
    monkeypatch.setattr(openrouter, "_catalog", (time.time() - 3700, {}))
    asyncio.run(openrouter.refresh_due())
    assert forced == [True]
    monkeypatch.setattr(openrouter, "_catalog_available", False)
    with pytest.raises(RuntimeError):
        asyncio.run(openrouter.refresh_due())
