"""Price rows: who may overwrite whom (manual > built-in/synced > auto), the
built-in defaults, auto-pricing from another spelling or the OpenRouter
catalog, and public catalog syncs. Every save reprices the model's history.
"""
import asyncio
import json

import httpx
import pytest

from app import db, pricing
from tests.core.usage._support import rollup_drift, source, user


@pytest.fixture
def no_listed_models(monkeypatch):
    # The pool catalogs auto_price also targets are process caches filled by
    # live fetches; tests name their targets through recorded usage instead.
    monkeypatch.setattr(pricing, "_listed_pool_models", set)


def _price(provider, model):
    return db.fetchone("SELECT * FROM model_prices WHERE provider=? AND model=?", (provider, model))


def _use(uid, provider, model, **usage):
    sid = db.fetchone("SELECT id FROM sources WHERE type=?", (provider,))
    sid = sid["id"] if sid else source(provider)
    db.record_usage(uid, sid, None, model, {"usage_status": "complete", **usage}, provider=provider)


def _cost(provider, model):
    row = db.fetchone("SELECT estimated_cost_micros AS c, pricing_known AS k FROM usage_events "
                      "WHERE source_type=? AND model=? ORDER BY id DESC LIMIT 1", (provider, model))
    return int(row["c"]), int(row["k"])


def test_a_manual_price_is_never_overwritten_by_a_sync_auto_or_builtin_row(fresh_db):
    uid = user()
    _use(uid, "grok", "grok-m", prompt_tokens=1000)
    db.save_model_price("grok", "grok-m", 2_000_000, None, 6_000_000, None, origin="manual")
    for origin in ("openrouter", pricing.AUTO_ORIGIN, "default"):
        db.save_model_price("grok", "grok-m", 9_000_000, None, 9_000_000, None, origin=origin)

    row = _price("grok", "grok-m")
    assert (row["origin"], row["input_micros_per_million"]) == ("manual", 2_000_000)
    assert _cost("grok", "grok-m") == (2000, 1)  # history stayed at the manual rate

    # A manual save does replace a synced row.
    db.save_model_price("grok", "grok-s", 1_000_000, None, 2_000_000, None, origin="openrouter")
    db.save_model_price("grok", "grok-s", 3_000_000, None, 4_000_000, None)
    row = _price("grok", "grok-s")
    assert (row["origin"], row["input_micros_per_million"]) == ("manual", 3_000_000)


def test_builtin_defaults_seed_once_refresh_stale_rows_and_keep_manual_edits(fresh_db):
    uid = user()
    # Recorded before any price exists; seeding reprices it at the inclusive
    # 200K long-context tier of grok-4.7 ($4 in, $1 cached, $12 out).
    _use(uid, "grok", "grok-4.7", prompt_tokens=200_000, cached_tokens=100_000, completion_tokens=1000)
    db.save_model_price("chatgpt", "gpt-5.5", 1, None, 1, None)
    db.save_model_price("kimi", "k3", 1, None, 1, None, origin=pricing.AUTO_ORIGIN)

    seeded = pricing.ensure_default_prices()

    assert "grok/grok-4.7" in seeded and "chatgpt/gpt-5.5" not in seeded
    assert _price("chatgpt", "gpt-5.5")["input_micros_per_million"] == 1
    assert (_price("kimi", "k3")["origin"], _price("kimi", "k3")["input_micros_per_million"]) == ("default", 3_000_000)
    assert _cost("grok", "grok-4.7") == (100_000 * 4 + 100_000 * 1 + 1000 * 12, 1)
    assert pricing.ensure_default_prices() == []

    db.execute("UPDATE model_prices SET cached_input_micros_per_million=1 WHERE provider='grok' AND model='grok-4.7'")
    assert pricing.ensure_default_prices() == ["grok/grok-4.7"]
    assert _price("grok", "grok-4.7")["cached_input_micros_per_million"] == 500_000
    assert rollup_drift() == {}


def test_a_manual_rate_edit_keeps_long_context_tiers_and_a_new_row_starts_with_the_builtin_ones(fresh_db):
    uid = user()
    tier = [{"min_prompt_tokens": 100_000, "input_rate": 3_000_000, "cached_rate": None,
             "cache_write_rate": None, "output_rate": 6_000_000}]
    db.save_model_price("grok", "grok-x", 1_000_000, None, 2_000_000, None, tiers=tier, origin="openrouter")
    _use(uid, "grok", "grok-x", prompt_tokens=100_000, completion_tokens=1000)
    _use(uid, "chatgpt", "gpt-5.5", prompt_tokens=272_001, completion_tokens=1000)

    # What the pricing page saves: base rates only.
    for provider, model in (("grok", "grok-x"), ("chatgpt", "gpt-5.5")):
        db.save_model_price(provider, model, 2_000_000, None, 4_000_000, None,
                            tiers=pricing.default_tiers(provider, model), keep_long_context=True)

    edited = _price("grok", "grok-x")
    assert (edited["origin"], edited["input_micros_per_million"]) == ("manual", 2_000_000)
    assert [t["input_rate"] for t in json.loads(edited["tiers_json"])] == [3_000_000]
    assert _cost("grok", "grok-x") == (100_000 * 3 + 1000 * 6, 1)
    # gpt-5.5's built-in tier above 272K: $10 in, $45 out.
    assert _cost("chatgpt", "gpt-5.5") == (272_001 * 10 + 1000 * 45, 1)
    assert rollup_drift() == {}


def test_auto_price_copies_another_spelling_of_the_model_and_reprices_history(fresh_db, no_listed_models):
    uid = user()
    db.save_model_price("chatgpt", "gpt-5.6-sol", 4_000_000, 400_000, 20_000_000, None, cache_write_rate=5_000_000)
    _use(uid, "devin", "gpt-5-6-sol-low", prompt_tokens=1000, completion_tokens=100)

    assert pricing.auto_price() == ["devin/gpt-5-6-sol-low"]

    row = _price("devin", "gpt-5-6-sol-low")
    assert row["origin"] == pricing.AUTO_ORIGIN
    assert (row["input_micros_per_million"], row["cached_input_micros_per_million"],
            row["cache_write_micros_per_million"], row["output_micros_per_million"]) == (4_000_000, 400_000, 5_000_000, 20_000_000)
    assert _cost("devin", "gpt-5-6-sol-low") == (1000 * 4 + 100 * 20, 1)
    assert pricing.auto_price() == []  # unchanged reference: nothing to do


def test_auto_price_prefers_the_same_provider_and_strips_tails_only_for_service_tiers(fresh_db, no_listed_models):
    uid = user()
    db.save_model_price("chatgpt", "gpt-5.6-sol", 4_000_000, None, 20_000_000, None)
    db.save_model_price("devin", "gpt-5.6-sol", 1_000_000, None, 2_000_000, None)
    db.save_model_price("grok", "grok-4", 2_000_000, None, 6_000_000, None)
    _use(uid, "devin", "gpt-5-6-sol-high", prompt_tokens=1000)
    _use(uid, "chatgpt", "gpt-5.6-sol-fast", prompt_tokens=1000)
    _use(uid, "grok", "grok-4-fast", prompt_tokens=1000)

    assert sorted(pricing.auto_price()) == ["chatgpt/gpt-5.6-sol-fast", "devin/gpt-5-6-sol-high"]

    # Devin's own row beats ChatGPT's for a Devin wire SKU.
    assert _price("devin", "gpt-5-6-sol-high")["input_micros_per_million"] == 1_000_000
    # Fast mode is a service tier that bills twice the standard rate.
    assert _price("chatgpt", "gpt-5.6-sol-fast")["input_micros_per_million"] == 8_000_000
    # On Grok "-fast" is a different model, never priced from grok-4.
    assert _price("grok", "grok-4-fast") is None and _cost("grok", "grok-4-fast") == (0, 0)


def test_auto_rows_follow_their_reference_and_yield_to_manual_and_builtin(fresh_db, no_listed_models):
    uid = user()
    db.save_model_price("chatgpt", "gpt-5.6-sol", 4_000_000, None, 20_000_000, None)
    _use(uid, "devin", "gpt-5-6-sol-low", prompt_tokens=1000)
    _use(uid, "cursor", "gpt-5.6-sol-max", prompt_tokens=1000)
    pricing.auto_price()

    db.save_model_price("chatgpt", "gpt-5.6-sol", 8_000_000, None, 20_000_000, None)
    db.save_model_price("cursor", "gpt-5.6-sol-max", 5_000_000, None, 5_000_000, None)
    assert pricing.auto_price() == ["devin/gpt-5-6-sol-low"]

    assert _cost("devin", "gpt-5-6-sol-low") == (8000, 1)
    cursor = _price("cursor", "gpt-5.6-sol-max")
    assert (cursor["origin"], cursor["input_micros_per_million"]) == ("manual", 5_000_000)
    assert rollup_drift() == {}


def test_an_auto_row_is_never_a_reference_for_another_model(fresh_db, no_listed_models):
    uid = user()
    db.save_model_price("zai", "glm-ref", 1_000_000, None, 1_000_000, None, origin=pricing.AUTO_ORIGIN)
    _use(uid, "kimi", "glm-ref", prompt_tokens=1000)

    assert pricing.auto_price() == []
    assert _price("kimi", "glm-ref") is None


def test_auto_price_falls_back_to_the_openrouter_catalog_but_not_its_free_records(fresh_db, no_listed_models):
    uid = user()
    _use(uid, "zai", "glm-9", prompt_tokens=1000, completion_tokens=1000)
    _use(uid, "zai", "glm-gift", prompt_tokens=1000)
    catalog = {"by_id": {
        "z-ai/glm-9": {"id": "z-ai/glm-9", "pricing": {"prompt": "0.000001", "completion": "0.000002"}},
        "z-ai/glm-gift": {"id": "z-ai/glm-gift", "free": True, "pricing": {"prompt": "0.000001", "completion": "0.000001"}},
    }}

    assert pricing.auto_price(catalog) == ["zai/glm-9"]

    row = _price("zai", "glm-9")
    assert (row["input_micros_per_million"], row["output_micros_per_million"], row["openrouter_id"]) == (
        1_000_000, 2_000_000, "z-ai/glm-9")
    assert _cost("zai", "glm-9") == (3000, 1)
    assert _price("zai", "glm-gift") is None


def test_auto_price_rates_api_key_and_openrouter_usage_but_not_local_servers(fresh_db, no_listed_models):
    uid = user()
    db.save_model_price("claude", "claude-sonnet-9", 3_000_000, None, 15_000_000, None)
    _use(uid, "anthropic", "claude-sonnet-9", prompt_tokens=1000)
    _use(uid, "openrouter", "x-ai/grok-9", prompt_tokens=1000, completion_tokens=1000)
    _use(uid, "openrouter", "x-ai/grok-9:free", prompt_tokens=1000)
    _use(uid, "openrouter", "x-ai/grok-old:free", prompt_tokens=1000)  # retired: gone from the catalog
    _use(uid, "llama", "claude-sonnet-9", prompt_tokens=1000)
    catalog = {"by_id": {
        "x-ai/grok-9": {"id": "x-ai/grok-9", "pricing": {"prompt": "0.000002", "completion": "0.000006"}},
        "x-ai/grok-9:free": {"id": "x-ai/grok-9:free", "free": True, "pricing": {"prompt": "0", "completion": "0"}},
    }}

    assert sorted(pricing.auto_price(catalog)) == [
        "anthropic/claude-sonnet-9", "openrouter/x-ai/grok-9", "openrouter/x-ai/grok-9:free",
        "openrouter/x-ai/grok-old:free"]

    # The vendor's own list price; OpenRouter's rate for each exact id, $0 when free.
    assert _cost("anthropic", "claude-sonnet-9") == (3000, 1)
    assert _cost("openrouter", "x-ai/grok-9") == (2000 + 6000, 1)
    assert _cost("openrouter", "x-ai/grok-9:free") == (0, 1)
    assert _cost("openrouter", "x-ai/grok-old:free") == (0, 1)
    assert _price("llama", "claude-sonnet-9") is None
    assert rollup_drift() == {}


def test_go_deepseek_rates_reprice_history_and_respect_reported_list_cost(fresh_db):
    uid = user()
    model = "deepseek-v4.1-flash"
    db.save_model_price("opencode_go", model, 300_000, 6000, 1_200_000, None, origin="auto")

    def record(at, mid=model, **extra):
        db.record_usage(uid, None, None, mid, {"prompt_tokens": 2000, "cached_tokens": 1000,
                                             "completion_tokens": 1000, **extra}, at, provider="opencode_go")

    record("2026-12-20T02:00:00Z")  # Sunday
    record("2026-12-21T01:00:00Z")
    record("2026-12-21T04:00:00Z", cost_micros=1234)
    pricing.auto_price(since_days=None)
    record("2026-12-21T06:00:00Z")
    record("2026-12-21T10:00:00Z")
    assert _costs("opencode_go", model) == [753, 1506, 1234, 1506, 753]
    record("2026-12-21T01:00:00Z", model + "-fast")
    pricing.auto_price(since_days=None)
    assert _costs("opencode_go", model + "-fast") == [3012]
    db.save_model_price("opencode_go", model, 100_000, 0, 0, None)
    assert _costs("opencode_go", model) == [100] * 5
    assert rollup_drift() == {}


def test_openrouter_sync_reads_a_given_catalog_without_fetching(fresh_db, monkeypatch):
    async def refuse(*args, **kwargs):
        raise AssertionError("fetched")

    monkeypatch.setattr(httpx.AsyncClient, "get", refuse)
    catalog = {"by_id": {"x-ai/grok-9": {"id": "x-ai/grok-9", "pricing": {"prompt": "0.000002", "completion": "0.000006"}}}}

    db.save_model_price("grok", "grok-9", 5_000_000, None, 5_000_000, None, origin="default")

    assert asyncio.run(pricing.sync_openrouter_prices(catalog))["models"] == ["x-ai/grok-9"]
    # OpenRouter's own row follows the catalog; the pool keeps the vendor's list price.
    assert _price("openrouter", "x-ai/grok-9")["input_micros_per_million"] == 2_000_000
    assert (_price("grok", "grok-9")["origin"], _price("grok", "grok-9")["input_micros_per_million"]) == (
        "default", 5_000_000)


def test_an_absurd_catalog_price_is_skipped_and_the_rest_imports(fresh_db):
    catalog = {"by_id": {
        "x-ai/grok-huge": {"id": "x-ai/grok-huge", "pricing": {"prompt": "1e999990", "completion": "0.000006"}},
        "x-ai/grok-9": {"id": "x-ai/grok-9", "pricing": {"prompt": "0.000002", "completion": "0.000006"}},
    }}

    assert asyncio.run(pricing.sync_openrouter_prices(catalog))["models"] == ["x-ai/grok-9"]
    assert _price("openrouter", "x-ai/grok-huge") is None


@pytest.fixture
def routerplus_feed(monkeypatch):
    models, requests = [], []

    def respond(request):
        requests.append(request)
        return httpx.Response(200, json={"models": models})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(respond), **kw))
    monkeypatch.setattr(pricing, "_routerplus_synced_at", 0.0)
    monkeypatch.setattr(pricing, "_auto_last_run", 0.0)
    return models, requests


def test_the_price_job_imports_each_fetched_catalog_once(fresh_db, monkeypatch, routerplus_feed):
    from app.sources import openrouter

    models, requests = routerplus_feed
    models.append({"id": "lab/model", "pricing_usd_per_million": {"prompt": "1", "completion": "2"}})
    fetched = [100.0]
    synced = []

    async def sync(catalog):
        synced.append(catalog)

    monkeypatch.setattr(openrouter, "cached_catalog", lambda: {"by_id": {"x/y": {}}})
    monkeypatch.setattr(openrouter, "cached_at", lambda: fetched[0])
    monkeypatch.setattr(pricing, "sync_openrouter_prices", sync)
    monkeypatch.setattr(pricing, "auto_price", lambda catalog, **kwargs: [])
    monkeypatch.setattr(pricing, "_synced_catalog_at", 0.0)
    for at, elapsed, count in ((100.0, 0, 1), (100.0, 3600, 1), (200.0, 86_400, 2)):
        fetched[0] = at
        monkeypatch.setattr(pricing.time, "time", lambda: 100_000 + elapsed)
        asyncio.run(pricing.auto_price_due())
        # RouterPlus imports even before any keys or usage, then once a day.
        assert len(requests) == count
        assert _price("routerplus", "lab/model")["input_micros_per_million"] == count * 1_000_000
        models[0]["pricing_usd_per_million"]["prompt"] = "2"

    assert len(synced) == 2
    for request in requests:
        assert request.method == "GET" and str(request.url) == "https://app.routerplus.com/api/models.json"
        assert not {"authorization", "x-api-key", "cookie"}.intersection(request.headers)


def test_routerplus_imports_exact_ids_and_live_primary_token_prices_only(fresh_db, routerplus_feed):
    models, _ = routerplus_feed
    other = {"pricing_usd_per_million": {"prompt": "99", "completion": "9"}}
    models.extend([
        {"id": "Lab/M:v1", "providers": [{**other, "scheduled_pricing": [other]}],
         "pricing_usd_per_million": {"prompt": "0.3", "cached_prompt": "0.006", "cache_write": "0.375",
                                     "completion": "1.2", "internal_reasoning": "0"}},
        {"id": "decider", "pricing_usd_per_million": {"prompt": "0", "completion": 0}},
        {"id": "image", "output_modalities": ["image"], **other},
        {"id": "no-price", "providers": [other]}, {"id": "off", "enabled": False, **other},
        {"id": "x" * 513, **other}, {"id": "partial", "pricing_usd_per_million": {"prompt": "1"}},
        {"id": "huge", "pricing_usd_per_million": {"prompt": "1e999990", "completion": "1"}},
        {"id": "negative", "pricing_usd_per_million": {"prompt": "1", "completion": "-1"}},
    ])
    assert asyncio.run(pricing.sync_routerplus_prices())["models"] == ["Lab/M:v1", "decider", "image"]
    row = _price("routerplus", "Lab/M:v1")
    assert row["origin"] == "routerplus" and row["synced_at"] and row["openrouter_id"] is None
    assert (row["input_micros_per_million"], row["output_micros_per_million"]) == (300_000, 1_200_000)
    assert (row["cached_input_micros_per_million"], row["cache_write_micros_per_million"]) == (6000, 375_000)
    assert (row["reasoning_known"], row["reasoning_micros_per_million"]) == (1, 0)
    _use(user(), "routerplus", "decider", prompt_tokens=100)
    assert _cost("routerplus:paid", "decider") == (0, 1)


def test_routerplus_keeps_valid_render_cards_not_their_dummy_token_rates(fresh_db, routerplus_feed):
    models, _ = routerplus_feed
    line = {"unit": "image", "cost_usd": "0.03", "billable": "output_image", "variant": "1K"}
    free = {"unit": "request", "cost_usd": "0", "billable": "request"}
    models.append({"id": "lab/render", "billing": "reported_cost",
                   "pricing_usd_per_million": {"prompt": "0", "completion": "1"},
                   "price_card": [{**line, "extra": 1}, free, {**line, "cost_usd": "-1"}, {**line, "cost_usd": "NaN"},
                                  {**line, "variant": "x" * 500}, {**line, "unit": "other"}]})
    asyncio.run(pricing.sync_routerplus_prices())
    assert _price("routerplus", "lab/render") is None
    cards = json.loads(db.fetchone("SELECT value FROM schema_meta WHERE key='routerplus_price_cards'")["value"])
    assert cards["synced_at"] and cards["models"] == {"lab/render": [line, free]}
    db.execute("DELETE FROM schema_meta WHERE key='routerplus_price_cards'")


def test_routerplus_tiers_include_cache_and_reasoning_and_floor_the_total(fresh_db, routerplus_feed):
    models, _ = routerplus_feed
    models.append({"id": "tiered", "pricing_usd_per_million": {
        "prompt": "2", "cached_prompt": "0.25", "cache_write": "2.5", "completion": "6", "internal_reasoning": "1",
        "tiers": [{"min_prompt_tokens": 10, "prompt": "3", "cached_prompt": "0", "cache_write": "4",
                   "completion": "7", "internal_reasoning": "0"}],
    }})
    asyncio.run(pricing.sync_routerplus_prices())
    uid = user()
    for prompt in (9, 10):
        _use(uid, "routerplus", "tiered", prompt_tokens=prompt, cached_tokens=3, cache_write_tokens=2,
             completion_tokens=4, reasoning_tokens=2)
    assert _costs("routerplus:paid", "tiered") == [27, 37]  # 27.75 below the inclusive tier


def test_routerplus_reprices_estimates_but_keeps_reported_charges_including_zero(fresh_db, routerplus_feed):
    from app.proxy import usage_from_obj

    uid = user()
    models, _ = routerplus_feed
    models.append({"id": "lab/m", "pricing_usd_per_million": {"prompt": "2", "completion": "4"}})
    _use(uid, "routerplus", "lab/m", prompt_tokens=1000, cached_tokens=300, cache_write_tokens=500)
    for cost in ("0.000123", 0):
        _use(uid, "routerplus", "lab/m", **usage_from_obj({"usage": {"prompt_tokens": 1000, "cost": cost}}))
    asyncio.run(pricing.sync_routerplus_prices())
    _use(uid, "routerplus", "lab/m", prompt_tokens=1000, cost_micros=456)
    assert _costs("routerplus:paid", "lab/m") == [2000, 123, 0, 456]
    models[0]["pricing_usd_per_million"]["prompt"] = "3"
    asyncio.run(pricing.sync_routerplus_prices())
    assert _costs("routerplus:paid", "lab/m") == [3000, 123, 0, 456]
    assert db.fetchone("SELECT cost_micros FROM provider_usage WHERE provider='routerplus'")["cost_micros"] == 3579
    assert rollup_drift() == {}


def test_routerplus_skips_manual_prices_and_only_refreshes_sync_time_if_unchanged(fresh_db, routerplus_feed):
    models, _ = routerplus_feed
    models.extend({"id": mid, "pricing_usd_per_million": {"prompt": "2", "completion": "4"}} for mid in ("manual", "m"))
    db.save_model_price("routerplus", "manual", 7_000_000, None, 0, None)
    asyncio.run(pricing.sync_routerplus_prices())
    db.execute("UPDATE model_prices SET synced_at='old', updated_at='old' WHERE origin='routerplus'")
    assert asyncio.run(pricing.sync_routerplus_prices())["models"] == ["m"]
    manual, synced = _price("routerplus", "manual"), _price("routerplus", "m")
    assert (manual["origin"], manual["input_micros_per_million"], manual["synced_at"]) == ("manual", 7_000_000, None)
    assert synced["synced_at"] != "old" and synced["updated_at"] == "old"


def test_routerplus_prices_are_never_borrowed_in_either_direction(fresh_db, no_listed_models):
    uid = user()
    db.save_model_price("routerplus", "lab/only-here", 1_000_000, None, 0, None, origin="routerplus")
    db.save_model_price("zai", "only-there", 2_000_000, None, 0, None)
    _use(uid, "zai", "only-here", prompt_tokens=1000)
    _use(uid, "routerplus", "lab/only-there", prompt_tokens=1000)
    assert pricing.auto_price() == []
    assert _price("zai", "only-here") is None and _price("routerplus", "lab/only-there") is None


def test_routerplus_failure_does_not_block_other_pricing(fresh_db, routerplus_feed, no_listed_models, monkeypatch):
    from app.sources import openai_compat, openrouter

    models, requests = routerplus_feed
    models.append({"id": "m", "pricing_usd_per_million": {"prompt": "2", "completion": "4"}})
    db.save_model_price("routerplus", "m", 1_000_000, None, 0, None, origin="routerplus")
    db.save_model_price("zai", "glm-z", 3_000_000, None, 0, None)
    _use(user(), "devin", "glm-z", prompt_tokens=1000)
    monkeypatch.setattr(openrouter, "cached_catalog", dict)
    monkeypatch.setattr(openai_compat, "CATALOG_BYTES", 1)
    asyncio.run(pricing.auto_price_due())
    assert _price("routerplus", "m")["input_micros_per_million"] == 1_000_000
    assert _cost("devin", "glm-z") == (3000, 1)
    monkeypatch.setattr(openai_compat, "CATALOG_BYTES", 1000)
    monkeypatch.setattr(pricing, "_auto_last_run", 0.0)
    asyncio.run(pricing.auto_price_due())
    assert len(requests) == 2 and _price("routerplus", "m")["input_micros_per_million"] == 2_000_000


def test_openrouter_sync_imports_rates_reprices_and_skips_manual_rows(fresh_db, monkeypatch):
    uid = user()
    _use(uid, "grok", "grok-9", prompt_tokens=1000, cached_tokens=400)
    db.save_model_price("grok", "grok-8", 7_000_000, None, 7_000_000, None)
    catalogs = {"x-ai": [
        {"id": "x-ai/grok-9", "pricing": {"prompt": "0.000002", "completion": "0.000006", "input_cache_read": "0.0000005"}},
        {"id": "x-ai/grok-8", "pricing": {"prompt": "0.000001", "completion": "0.000001"}},
        {"id": "x-ai/grok-7:free", "pricing": {"prompt": "0", "completion": "0"}},
        {"id": "x-ai/grok-6", "pricing": {"prompt": "0.000001"}},  # no completion rate: skipped
    ]}

    def handler(request):
        return httpx.Response(200, json={"data": catalogs.get(request.url.params["model_authors"], [])})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(transport=httpx.MockTransport(handler)))

    result = asyncio.run(pricing.sync_openrouter_prices())

    assert result["models"] == ["x-ai/grok-7:free", "x-ai/grok-8", "x-ai/grok-9"]
    synced = _price("grok", "grok-9")
    assert (synced["origin"], synced["input_micros_per_million"], synced["cached_input_micros_per_million"]) == (
        "openrouter", 2_000_000, 500_000)
    assert _cost("grok", "grok-9") == (600 * 2 + 400 // 2, 1)
    assert (_price("grok", "grok-8")["origin"], _price("grok", "grok-8")["input_micros_per_million"]) == ("manual", 7_000_000)
    assert _price("grok", "grok-7") is None and _price("openrouter", "x-ai/grok-7:free") is not None
    assert _price("grok", "grok-6") is None


def _costs(provider, model):
    return [int(row["c"]) for row in db.fetchall(
        "SELECT estimated_cost_micros AS c FROM usage_events WHERE source_type=? AND model=? ORDER BY id",
        (provider, model))]


def test_nanogpt_prices_a_paid_claude_cache_write_at_twice_input(fresh_db, no_listed_models, monkeypatch):
    from app.sources import nanogpt

    rates = {"prompt": 3, "completion": 15, "cacheReadInputPer1kTokens": 0.0003, "cacheWriteInputPer1kTokens": 0.00375}
    catalog = {"anthropic/claude-z": {"pricing": rates}, "openai/gpt-z": {"pricing": rates}}
    monkeypatch.setattr(nanogpt, "catalog_record", lambda model: catalog.get(nanogpt.upstream_id(model)))
    uid = user()
    claude, other = nanogpt.public_id("anthropic/claude-z"), nanogpt.public_id("openai/gpt-z")
    for model in (claude, other):
        _use(uid, "nanogpt", model, prompt_tokens=1000, cache_write_tokens=1000)

    assert sorted(pricing.auto_price()) == [f"nanogpt/{claude}", f"nanogpt/{other}"]

    # Fuse's one-hour cache helper: 2x input, not the catalog's 5-minute rate.
    assert _price("nanogpt", claude)["cache_write_micros_per_million"] == 6_000_000
    assert _cost("nanogpt", claude) == (6000, 1)
    assert _price("nanogpt", other)["cache_write_micros_per_million"] == 3_750_000
    assert _cost("nanogpt", other) == (3750, 1)


def test_lyber_models_are_priced_from_its_public_catalog(fresh_db, no_listed_models, monkeypatch):
    from app.sources import lyber

    monkeypatch.setattr(lyber, "_prices", (0, lyber.parse_catalog({"data": [{"id": "kimi-k31-pro-abliterated", "billing": {
        "input_micro_usdc_per_million_tokens": 4_000_000, "cached_input_micro_usdc_per_million_tokens": 400_000,
        "output_micro_usdc_per_million_tokens": 15_000_000}}]})))
    _use(user(), "lyber", "kimi-k31-pro-abliterated", prompt_tokens=1000)

    assert pricing.auto_price() == ["lyber/kimi-k31-pro-abliterated"]
    assert _price("lyber", "kimi-k31-pro-abliterated")["cached_input_micros_per_million"] == 400_000
    assert _cost("lyber", "kimi-k31-pro-abliterated") == (4000, 1)


def test_refuseless_long_context_starts_one_token_past_its_threshold(fresh_db, no_listed_models, monkeypatch):
    from app.sources import refuseless

    rec = {"pricing": {"input_per_m": 1, "output_per_m": 2,
                       "long_context": {"threshold": 128_000, "input_per_m": 2, "output_per_m": 4}}}
    monkeypatch.setattr(refuseless, "catalog_record", lambda model: rec)
    uid = user()
    for prompt in (128_000, 128_001):
        _use(uid, "refuseless", "rl-model", prompt_tokens=prompt)

    assert pricing.auto_price() == ["refuseless/rl-model"]

    assert _costs("refuseless", "rl-model") == [128_000, 128_001 * 2]


def test_claude_long_context_starts_over_100k_prompt_tokens(fresh_db):
    pricing.ensure_default_prices()
    uid = user()
    for prompt in (100_000, 100_001):
        _use(uid, "claude", "claude-haiku-5-5", prompt_tokens=prompt)

    # $0.10/M up to 100,000 tokens, $0.50/M for the whole prompt above.
    assert _costs("claude", "claude-haiku-5-5") == [10_000, 50_001]


def test_openrouter_sync_keeps_a_manual_openrouter_row_and_prices_only_listed_pool_models(fresh_db, monkeypatch):
    from app.sources import chatgpt_catalog

    monkeypatch.setattr(chatgpt_catalog, "_models_cache", (0.0, ["gpt-listed"]))
    db.save_model_price("openrouter", "x-ai/grok-9", 5_000_000, None, 5_000_000, None)
    rates = {"prompt": "0.000001", "completion": "0.000002"}
    catalogs = {
        "x-ai": [{"id": "x-ai/grok-9", "pricing": {"prompt": "0.000002", "completion": "0.000006"}}],
        "openai": [{"id": f"openai/{model}", "pricing": rates} for model in ("gpt-listed", "gpt-5.6-sol", "gpt-unlisted")],
    }

    def handler(request):
        return httpx.Response(200, json={"data": catalogs.get(request.url.params["model_authors"], [])})

    real = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real(transport=httpx.MockTransport(handler)))

    result = asyncio.run(pricing.sync_openrouter_prices())

    assert "x-ai/grok-9" not in result["models"]
    kept = _price("openrouter", "x-ai/grok-9")
    assert (kept["origin"], kept["input_micros_per_million"]) == ("manual", 5_000_000)
    assert _price("chatgpt", "gpt-listed")["origin"] == "openrouter"
    # A built-in list price is the vendor's: one OpenRouter endpoint's rate never replaces it.
    assert _price("chatgpt", "gpt-5.6-sol") is None
    # Off the ChatGPT pool's list: priced for OpenRouter only ("openai" is a local, free type).
    assert _price("chatgpt", "gpt-unlisted") is None and _price("openai", "gpt-unlisted") is None
    assert _price("openrouter", "openai/gpt-unlisted") is not None and "openai/gpt-unlisted" in result["models"]


def test_builtin_defaults_replace_synced_pool_rows_retire_stale_ones_and_drop_local_synced_rows(fresh_db, no_listed_models):
    uid = user()
    db.save_model_price("chatgpt", "gpt-5.6-sol", 5_500_000, None, 33_000_000, None, origin="openrouter")
    db.save_model_price("devin", "devin/claude-opus-5", 15_000_000, None, 75_000_000, None, origin="default")
    db.save_model_price("openai", "gpt-oss-20b", 30_000, None, 130_000, None, origin="openrouter")
    _use(uid, "openai", "gpt-oss-20b", prompt_tokens=1_000_000)

    pricing.ensure_default_prices()

    synced = _price("chatgpt", "gpt-5.6-sol")
    assert (synced["origin"], synced["input_micros_per_million"]) == ("default", 5_000_000)
    # Left the defaults: an auto row now, following Devin's own claude-opus-5.
    assert _price("devin", "devin/claude-opus-5")["origin"] == pricing.AUTO_ORIGIN
    assert "devin/devin/claude-opus-5" in pricing.auto_price()
    assert _price("devin", "devin/claude-opus-5")["input_micros_per_million"] == 5_000_000
    # A local OpenAI-compatible server is free: its history is unpriced again.
    assert _price("openai", "gpt-oss-20b") is None and _cost("openai", "gpt-oss-20b") == (0, 0)
    assert rollup_drift() == {}


def test_variant_suffixes_and_fireworks_spelling_price_from_the_base_model(fresh_db, no_listed_models):
    uid = user()
    db.save_model_price("ollama", "gemma4", 140_000, None, 400_000, None)
    db.save_model_price("anthropic", "claude-z", 4_000_000, None, 20_000_000, None)
    db.save_model_price("moonshot", "kimi-k9.1-pro", 2_000_000, None, 10_000_000, None)
    for provider, model in (("ollama", "gemma4:31b"), ("cursor", "claude-z@1m:max"), ("cursor", "claude-z:fast"),
                            ("fireworks", "accounts/fireworks/models/kimi-k9p1-pro")):
        _use(uid, provider, model, prompt_tokens=1_000_000)

    assert len(pricing.auto_price()) == 4

    assert _cost("ollama", "gemma4:31b") == (140_000, 1)
    assert _cost("cursor", "claude-z@1m:max") == (4_000_000, 1)
    assert _cost("cursor", "claude-z:fast") == (8_000_000, 1)  # Fast mode: twice the rate
    assert _cost("fireworks", "accounts/fireworks/models/kimi-k9p1-pro") == (2_000_000, 1)


def test_nanogpt_prices_its_prefixed_router_ids_and_long_context_tiers(fresh_db, no_listed_models, monkeypatch):
    from app.sources import nanogpt

    catalog = {"by_id": {
        "nanogpt/coding-router": {"pricing": {"prompt": 1.1, "completion": 2.2}},
        "openai/gpt-z": {"pricing": {"prompt": 10, "completion": 50, "highContextThresholdTokens": 272000,
                                     "inputPer1kTokensAbove200k": 0.02, "outputPer1kTokensAbove200k": 0.075}},
    }}
    monkeypatch.setattr(nanogpt, "cached_catalog", lambda: catalog)
    uid = user()
    _use(uid, "nanogpt", "nanogpt/coding-router", prompt_tokens=1_000_000)
    for prompt in (272_000, 272_001):
        _use(uid, "nanogpt", "openai/gpt-z", prompt_tokens=prompt)

    assert sorted(pricing.auto_price()) == ["nanogpt/nanogpt/coding-router", "nanogpt/openai/gpt-z"]

    assert _cost("nanogpt", "nanogpt/coding-router") == (1_100_000, 1)
    # Above the threshold the whole request bills at the long-context rate.
    assert _costs("nanogpt", "openai/gpt-z") == [272_000 * 10, 272_001 * 20]


def test_a_claude_pool_model_priced_from_the_catalog_takes_its_one_hour_write(fresh_db, no_listed_models):
    uid = user()
    _use(uid, "claude", "claude-z", prompt_tokens=1000)
    catalog = {"by_id": {"anthropic/claude-z": {"id": "anthropic/claude-z", "pricing": {
        "prompt": "0.000008", "completion": "0.00004", "input_cache_write": "0.00001", "input_cache_write_1h": "0.000016"}}}}

    assert pricing.auto_price(catalog) == ["claude/claude-z"]

    # The pool marks every breakpoint for an hour: 2x input, not the 5-minute 1.25x.
    assert _price("claude", "claude-z")["cache_write_micros_per_million"] == 16_000_000


def test_grok_pool_usage_costs_its_estimate_and_old_reported_costs_are_dropped_once(fresh_db, monkeypatch):
    from tests.core.usage._support import cost_sums

    def reported():
        return [row["r"] for row in db.fetchall("SELECT reported_cost_micros AS r FROM usage_events ORDER BY id")]

    db.execute("DELETE FROM schema_meta WHERE key='estimate_costs:grok'")  # kept between tests
    uid = user()
    db.save_model_price("grok", "grok-z", 2_000_000, None, 6_000_000, None)
    # Recorded while the pool's discounted cost still counted.
    monkeypatch.setattr(db, "_trusts_reported_cost", lambda provider: True)
    _use(uid, "grok", "grok-z", prompt_tokens=1_000_000, cost_micros=680_000)
    monkeypatch.undo()
    _use(uid, "grok", "grok-z", prompt_tokens=1_000_000, cost_micros=680_000)
    # A model with no price yet keeps the reported cost: better than none.
    _use(uid, "grok", "grok-new", prompt_tokens=1_000_000, cost_micros=500_000)
    assert reported() == [680_000, None, 500_000]

    pricing.drop_untrusted_costs()

    assert reported() == [None, None, 500_000]
    sums = cost_sums()
    assert (sums["events"], sums["providers"], sums["hourly"]) == (4_500_000, 4_500_000, 4_500_000)
    assert rollup_drift() == {}
    monkeypatch.setattr(db, "drop_reported_costs", lambda *args: pytest.fail("history walked twice"))
    pricing.drop_untrusted_costs()  # once per provider


def test_the_first_price_pass_reaches_history_older_than_the_window(fresh_db, no_listed_models):
    db.execute("DELETE FROM schema_meta WHERE key=?", (pricing._HISTORY_PRICED,))  # kept between tests
    uid = user()
    sid = source("devin")
    for model in ("glm-old", "glm-later"):
        db.record_usage(uid, sid, None, model, {"usage_status": "complete", "prompt_tokens": 1000},
                        at="2020-01-01T00:00:00Z", provider="devin")
    db.save_model_price("zai", "glm-old", 1_000_000, None, 1_000_000, None)

    assert pricing.auto_price() == []  # outside the 30-day window
    assert pricing._auto_price_pass(None) == ["devin/glm-old"]
    assert _cost("devin", "glm-old") == (1000, 1)

    # Once only: later passes keep to the window.
    db.save_model_price("zai", "glm-later", 1_000_000, None, 1_000_000, None)
    assert pricing._auto_price_pass(None) == []
    assert rollup_drift() == {}
