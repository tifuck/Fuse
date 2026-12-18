"""Experiential Labs: every user brings their own key, so catalogs are private
per user and per key revision, explabs/ ids route only to the caller's own
key, and chat sends a minimal payload with Fuse's internal fields removed.
"""
import asyncio
import json

import httpx
import pytest
from fastapi import HTTPException

from app import api, chat_runs, db
import app.sources as sources
from app.sources import explabs, pool_pick
from tests.core.helpers import quick_user

from ._support import completion, cred_row, route, source

MODELS = {"data": [{"id": "alpha"}, {"id": "beta"}]}
META = {"models": [
    {"model": {"slug": "alpha", "display_name": "Alpha", "context_window": 200000,
               "input_modalities": ["text", "image"]},
     "providers": [{"capabilities": {"supported_reasoning_efforts": ["low", "high"]}},
                   {"routable": False, "capabilities": {"supported_reasoning_efforts": ["max"]}}]},
    {"model": {"slug": "beta", "output_modalities": ["image"]}},
    {"model": {"slug": "smuggled"}},
]}


@pytest.fixture
def lab(fresh_db, upstream):
    sid = explabs.ensure_explabs_source()
    return sid, quick_user("a@core.test"), quick_user("b@core.test")


def _add(sid, uid, secret):
    return asyncio.run(explabs.add_user_key(sid, secret, uid))


def test_catalogs_are_private_per_key_and_metadata_cannot_add_models(lab, upstream):
    sid, a, b = lab
    upstream.on("GET", "/v1/models", lambda r: httpx.Response(
        200, json=MODELS if r.headers["authorization"] == "Bearer xl-key-a" else {"data": [{"id": "gamma"}]}))
    upstream.on("GET", "/api/models", httpx.Response(200, json=META))

    _add(sid, a, "xl-key-a")
    _add(sid, b, "xl-key-b")

    a_cat = explabs.cached_catalog(a)
    assert list(a_cat["by_id"]) == ["alpha"]  # beta is image-only, smuggled was never callable
    alpha = a_cat["by_id"]["alpha"]
    assert (alpha["name"], alpha["context_length"], alpha["image"], alpha["reasoning_efforts"]) == (
        "Alpha", 200000, True, ["low", "high"])
    assert list(explabs.cached_catalog(b)["by_id"]) == ["gamma"]
    assert asyncio.run(explabs.resolve("explabs/alpha", b)) is None
    assert asyncio.run(explabs.resolve("explabs/alpha", a)) == "alpha"


def test_a_failed_replacement_keeps_the_working_key_and_a_duplicate_key_is_refused(lab, upstream):
    sid, a, b = lab
    upstream.on("GET", "/v1/models", lambda r: httpx.Response(401) if "bad" in r.headers["authorization"]
                else httpx.Response(200, json=MODELS))
    upstream.on("GET", "/api/models", httpx.Response(404))
    cid, _ = _add(sid, a, "xl-key-a")

    assert _add(sid, a, "xl-key-bad") == (None, "Experiential Labs rejected the API key.")
    assert _add(sid, b, "xl-key-a") == (None, "That key is already linked to another account.")
    from app import accounts
    assert accounts.cred_secret(cred_row(cid)) == "xl-key-a"
    assert list(explabs.cached_catalog(a)["by_id"]) == ["alpha", "beta"]


def test_a_catalog_401_disables_the_key_on_the_second_strike_but_a_quota_error_keeps_it(lab, upstream, monkeypatch):
    sid, a, b = lab
    ca = explabs.accounts.add_credential(sid, "k", "xl-key-a", extra={"role": "user"}, donated_by=a)
    cb = explabs.accounts.add_credential(sid, "k", "xl-key-b", extra={"role": "user"}, donated_by=b)
    upstream.on("GET", "/v1/models", lambda r: httpx.Response(401) if r.headers["authorization"].endswith("a")
                else httpx.Response(429, json={"error": {"code": "insufficient_quota"}}))

    assert asyncio.run(explabs.fetch_catalog(a)) == {"by_id": {}}
    assert not cred_row(ca)["disabled"]
    from types import SimpleNamespace

    now = pool_pick.time.time()
    monkeypatch.setattr(pool_pick, "time", SimpleNamespace(time=lambda: now + pool_pick.AUTH_RECHECK_SECONDS))
    asyncio.run(explabs.fetch_catalog(a, force=True))
    assert cred_row(ca)["disabled"]

    with pytest.raises(explabs.CatalogError):
        asyncio.run(explabs.fetch_catalog(b))
    assert not cred_row(cb)["disabled"]
    # A first fetch that fails degrades to "not routable now", never a 500.
    assert asyncio.run(explabs.resolve("explabs/alpha", b)) is None


def test_a_catalog_fetched_under_a_key_replaced_meanwhile_is_discarded(lab, upstream):
    sid, a, _b = lab
    cid = explabs.accounts.add_credential(sid, "k", "xl-key-a", extra={"role": "user"}, donated_by=a)

    def replaced_meanwhile(request):
        db.execute("UPDATE credentials SET secret=? WHERE id=?", (explabs.encrypt("xl-key-new"), cid))
        return httpx.Response(200, json=MODELS)

    upstream.on("GET", "/v1/models", replaced_meanwhile)
    upstream.on("GET", "/api/models", httpx.Response(404))

    assert asyncio.run(explabs.fetch_catalog(a)) == {"by_id": {}}
    assert explabs.cached_catalog(a) is None


def test_chat_sends_a_minimal_payload_on_the_callers_key(lab, upstream):
    sid, a, _b = lab
    upstream.on("GET", "/v1/models", httpx.Response(200, json=MODELS))
    upstream.on("GET", "/api/models", httpx.Response(404))
    upstream.on("POST", "/chat/completions", httpx.Response(
        200, json=completion(usage={"prompt_tokens": 3, "completion_tokens": 1, "cost": 0}),
        headers={"x-request-id": "rid-1", "x-gateway-provider": "prov", "set-cookie": "s=1"}))
    _add(sid, a, "xl-key-a")
    messages = [{"role": "user", "content": "x", "_fuse_meta": {"secret": 1}}]
    body = {"model": "explabs/alpha", "messages": messages, "_fuse_trace": 1, "session_id": "raw", "models": ["z"]}
    src = explabs.ExperientialLabsSource({"id": sid, "name": "x"}, {}, [])

    result = asyncio.run(src.chat(body, user_id=a, session_id="fx:scoped"))

    (sent,) = upstream.sent("/chat/completions")
    assert sent == {"model": "alpha", "messages": [{"role": "user", "content": "x"}], "prompt_cache_key": "fx:scoped"}
    assert upstream.headers("/chat/completions")[0]["authorization"] == "Bearer xl-key-a"
    assert messages[0]["_fuse_meta"] == {"secret": 1}  # history is not mutated
    assert result.usage["cost_micros"] == 0  # a reported zero is not an unknown cost
    assert result.response_headers == {"x-request-id": "rid-1", "x-gateway-provider": "prov"}


def test_chat_errors_keep_quota_answers_and_hide_a_rejected_key(lab, upstream):
    sid, a, _b = lab
    upstream.on("GET", "/v1/models", httpx.Response(200, json=MODELS))
    upstream.on("GET", "/api/models", httpx.Response(404))
    upstream.on("POST", "/chat/completions",
                httpx.Response(429, json={"error": {"code": "insufficient_quota", "message": "key_daily_cap"}},
                               headers={"retry-after": "30"}),
                httpx.Response(401, json={"error": {"message": "bad key"}}))
    _add(sid, a, "xl-key-a")
    src = explabs.ExperientialLabsSource({"id": sid, "name": "x"}, {}, [])
    chat = lambda: asyncio.run(src.chat({"model": "explabs/alpha", "messages": []}, user_id=a))

    quota = chat()
    assert quota.status == 429 and quota.response_headers["Retry-After"] == "30"
    rejected = chat()
    assert (rejected.status, rejected.body["error"]["code"]) == (502, "invalid_key")


def test_explabs_ids_need_the_callers_own_key_and_never_take_a_generic_route(lab, upstream):
    sid, a, b = lab
    other = source("openai", {"base_url": "https://up.test"})
    route("explabs/alpha", other)
    upstream.on("GET", "/v1/models", httpx.Response(200, json=MODELS))
    upstream.on("GET", "/api/models", httpx.Response(404))
    upstream.on("POST", "experientiallabs.ai/v1/chat", httpx.Response(200, json=completion()))
    _add(sid, a, "xl-key-a")

    def invoke(uid):
        return asyncio.run(api.invoke_chat(chat_runs.internal_request(uid), {"id": uid},
                                           {"model": "explabs/alpha", "messages": [{"role": "user", "content": "x"}]}))

    with pytest.raises(HTTPException) as caught:
        invoke(b)
    assert (caught.value.status_code, caught.value.detail) == (
        403, "Connect an Experiential Labs API key to use its models")
    _user, src, upstream_model, _req, result = invoke(a)
    assert (src.type_id, upstream_model, result.status) == ("explabs", "alpha", 200)
    assert not upstream.calls("up.test")


# --- Provider pins -----------------------------------------------------------------

LANES = {"slug": "alpha", "providers": [
    {"provider": "openai", "status": "active", "routable": True, "input_nano_usd_per_million": 300000000,
     "output_nano_usd_per_million": 900000000, "uptime_30d": 99.94, "throughput_tps": 81.27, "latency_p50_ms": 420},
    {"id": "byok:c1", "provider": "openai", "status": "active", "routable": None, "route_id": "rt_1",
     "input_nano_usd_per_million": 100000000, "cached_input_nano_usd_per_million": 10000000,
     "output_nano_usd_per_million": 500000000},
    {"provider": "fireworks", "status": "inactive", "input_nano_usd_per_million": 50000000,
     "output_nano_usd_per_million": 50000000},
    {"provider": "experiential_cloud", "status": "active", "routable": False},
    {"provider": "", "status": "active"},
]}


@pytest.fixture(autouse=True)
def _no_provider_cache():
    explabs._providers.clear()
    yield
    explabs._providers.clear()


def _pinned_lab(lab, upstream):
    sid, a, b = lab
    upstream.on("GET", "/v1/models", httpx.Response(200, json=MODELS))
    upstream.on("GET", "/api/models/alpha/providers", httpx.Response(200, json=LANES), httpx.Response(503))
    upstream.on("GET", "/api/models", httpx.Response(404))
    _add(sid, a, "xl-key-a")
    return sid, a, b


def test_provider_lanes_become_one_priced_row_per_name_cheapest_first(lab, upstream):
    _sid, a, b = _pinned_lab(lab, upstream)

    rows = asyncio.run(explabs.fetch_model_providers(a, "alpha"))

    blank = {"context": None, "quantization": "", "privacy_url": "", "variants": []}
    assert rows == [
        {"slug": "fireworks", "name": "fireworks", "input": 0.05, "output": 0.05, "cache_read": None,
         "uptime": None, "up": False, "throughput": None, "latency": None, **blank},
        # The BYOK lane is cheaper; the name stays up because a lane of it is.
        {"slug": "openai", "name": "openai", "input": 0.1, "output": 0.5, "cache_read": 0.01,
         "uptime": None, "up": True, "throughput": None, "latency": None, **blank},
        {"slug": "experiential_cloud", "name": "experiential_cloud", "input": None, "output": None,
         "cache_read": None, "uptime": None, "up": False, "throughput": None, "latency": None, **blank},
    ]
    assert upstream.headers("/alpha/providers", "GET")[0]["authorization"] == "Bearer xl-key-a"
    # Cached per key: a later outage still answers, and a user without a key gets nothing.
    explabs._providers[next(iter(explabs._providers))] = (0.0, rows)
    assert asyncio.run(explabs.fetch_model_providers(a, "alpha")) == rows
    assert asyncio.run(explabs.fetch_model_providers(b, "alpha")) is None
    explabs._providers.clear()
    assert asyncio.run(explabs.fetch_model_providers(a, "alpha")) is None


def test_stats_of_a_single_lane_are_reported_in_drawer_units(lab, upstream):
    sid, a, _b = lab
    upstream.on("GET", "/v1/models", httpx.Response(200, json=MODELS))
    upstream.on("GET", "/api/models/alpha/providers", httpx.Response(200, json={"providers": LANES["providers"][:1]}))
    upstream.on("GET", "/api/models", httpx.Response(404))
    _add(sid, a, "xl-key-a")

    (row,) = asyncio.run(explabs.fetch_model_providers(a, "alpha"))
    assert (row["input"], row["output"], row["uptime"], row["throughput"], row["latency"], row["up"]) == (
        0.3, 0.9, 99.9, 81.3, 0.42, True)


def test_the_drawer_saves_clears_and_caps_pins(lab, upstream):
    from app import accounts
    from app.config import ROOT
    from tests.core.auth._support import anonymous, sign_in, web_client

    _sid, a, b = _pinned_lab(lab, upstream)
    (ROOT / "data" / "desktop-releases").mkdir(parents=True, exist_ok=True)
    with web_client() as client:
        anonymous(client)
        assert client.get("/sources/explabs/providers", params={"model": "alpha"}).status_code == 401
        sign_in(client, b)
        assert client.get("/sources/explabs/providers", params={"model": "alpha"}).json() == {
            "error": "Add your Experiential Labs key first."}
        sign_in(client, a)
        assert client.get("/sources/explabs/providers", params={"model": "explabs/nope"}).status_code == 404
        drawer = client.get("/sources/explabs/providers", params={"model": "explabs/alpha"}).json()
        assert [p["slug"] for p in drawer["providers"]] == ["fireworks", "openai", "experiential_cloud"]
        assert drawer["selected"] == []

        saved = client.post("/sources/explabs/providers",
                            json={"model": "explabs/alpha", "providers": ["openai", " openai", 7, "fireworks"]})
        assert saved.json() == {"selected": ["openai", "fireworks"]}
        assert explabs.pinned_counts(a) == {"alpha": 2}
        assert client.get("/sources/explabs/providers", params={"model": "alpha"}).json()["selected"] == [
            "openai", "fireworks"]
        assert client.post("/sources/explabs/providers", json={"model": "alpha", "providers": "openai"}).status_code == 400
        assert client.post("/sources/explabs/providers", json={"model": "alpha", "providers": []}).json() == {"selected": []}
        assert explabs.pinned_counts(a) == {}

        cred = explabs.user_credential(a)
        extra = accounts.cred_extra(cred)
        extra["provider_pins"] = {f"m{i}": ["openai"] for i in range(explabs.MAX_PINNED_MODELS)}
        accounts.update_extra(cred["id"], extra)
        capped = client.post("/sources/explabs/providers", json={"model": "alpha", "providers": ["openai"]})
    assert (capped.status_code, capped.json()) == (400, {"error": "You can pin providers on up to 200 models."})
    assert "alpha" not in explabs.provider_pins(a)


def test_chat_sends_pins_as_provider_only_unless_the_caller_routes_itself(lab, upstream):
    sid, a, _b = lab
    upstream.on("GET", "/v1/models", httpx.Response(200, json=MODELS))
    upstream.on("GET", "/api/models", httpx.Response(404))
    upstream.on("POST", "/chat/completions", httpx.Response(200, json=completion()))
    _add(sid, a, "xl-key-a")
    assert explabs.set_model_providers(a, "alpha", ["openai", "fireworks"])
    src = explabs.ExperientialLabsSource({"id": sid, "name": "x"}, {}, [])
    own = {"order": ["deepinfra"]}

    asyncio.run(src.chat({"model": "explabs/alpha", "messages": []}, user_id=a))
    asyncio.run(src.chat({"model": "explabs/alpha", "messages": [], "provider": own}, user_id=a))
    asyncio.run(src.chat({"model": "explabs/beta", "messages": []}, user_id=a))

    pinned, caller, other = upstream.sent("/chat/completions")
    assert pinned["provider"] == {"only": ["openai", "fireworks"], "allow_fallbacks": True}
    assert caller["provider"] == {"order": ["deepinfra"]}
    assert "provider" not in other


def test_a_stale_catalog_lists_from_sync_code_without_a_running_loop(lab, upstream):
    # The Sources page is a sync route: a stale catalog must still list there.
    sid, a, _b = lab
    upstream.on("GET", "/v1/models", httpx.Response(200, json=MODELS))
    upstream.on("GET", "/api/models", httpx.Response(404))
    _add(sid, a, "xl-key-a")
    revision, _at, catalog = explabs._catalogs[a]
    explabs._catalogs[a] = (revision, _at - explabs.CATALOG_TTL - 1, catalog)

    assert sources.choosable_models(a, {"explabs"})["explabs"] == ["explabs/alpha", "explabs/beta"]


def test_provider_pins_survive_removing_the_key_and_linking_one_again(lab, upstream):
    sid, a, _b = lab
    upstream.on("GET", "/v1/models", httpx.Response(200, json=MODELS))
    upstream.on("GET", "/api/models", httpx.Response(404))
    cid, _ = _add(sid, a, "xl-key-a")
    explabs.set_model_providers(a, "alpha", ["p1"])
    explabs.disable_credential(cid)

    _add(sid, a, "xl-key-new")
    assert explabs.provider_pins(a) == {"alpha": ["p1"]}


def test_a_window_survives_metadata_without_one_and_a_restart(lab, upstream, monkeypatch):
    from app import context_meter

    sid, a, _b = lab
    upstream.on("GET", "/v1/models", httpx.Response(200, json={"data": [{"id": "alpha", "context_length": 131072}]}))
    upstream.on("GET", "/api/models", httpx.Response(200, json={"models": [{"model": {"slug": "alpha"}}]}))
    _add(sid, a, "xl-key-a")
    assert explabs.cached_catalog(a)["by_id"]["alpha"]["context_length"] == 131072

    monkeypatch.setattr(context_meter, "_WINDOW_CACHE", {})
    monkeypatch.setattr(context_meter, "_STORED", {})
    assert context_meter.window_for("explabs/alpha", "explabs") == 131072
