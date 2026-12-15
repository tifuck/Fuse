"""Usage events and every rollup keep the same costs across price and lane changes."""
import asyncio
from datetime import datetime, timedelta, timezone

from app import accounts, db, pricing, stats
from app.sources import nanogpt
from scripts import rebuild_usage_rollups as rebuild
from tests.core.usage._support import api_key, cost_sums, rollup_drift, source, user


def _ago(hours):
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_the_first_grok_price_supersedes_discounted_usage_after_cleanup(fresh_db):
    uid = user()
    sid, key = source("grok"), api_key(uid)
    cred = accounts.add_credential(sid, "pool", "secret", donated_by=uid)
    pricing.drop_untrusted_costs()
    db.record_usage(uid, sid, cred, "new", {"prompt_tokens": 1000, "cost_micros": 100}, key_id=key)
    assert set(cost_sums().values()) == {100}
    db.save_model_price("grok", "new", 1_000_000, None, 0, None)
    assert db.fetchone("SELECT reported_cost_micros FROM usage_events")["reported_cost_micros"] is None
    assert set(cost_sums().values()) == {1000} and rollup_drift() == {}


def test_repricing_extreme_events_saturates_the_batch_and_existing_rollups(fresh_db):
    uid = user()
    sid, key = source("zai"), api_key(uid)
    cred = accounts.add_credential(sid, "pool", "secret", donated_by=uid)
    stamp = _ago(2)
    db.save_model_price("zai", "model", 1, None, 0, None)
    for n in (10**20, 10**20):
        db.record_usage(uid, sid, cred, "model", {"prompt_tokens": n}, stamp, key_id=key)
    db.save_model_price("zai", "model", 1_000_000, None, 0, None)
    assert not db.fetchone("SELECT 1 FROM schema_meta WHERE key LIKE 'reprice_pending:%'")
    assert set(v for k, v in cost_sums().items() if k != "events") == {db.SQLITE_INT_MAX}
    assert rollup_drift() == {}
    db.delete_model_price("zai", "model")
    assert set(cost_sums().values()) == {0} and rollup_drift() == {}


def test_nanogpt_pins_keep_their_lane_across_repricing_and_catalog_changes(fresh_db, monkeypatch):
    uid, sid = user(), nanogpt.ensure_nanogpt_source()
    cred = accounts.add_credential(sid, "pool", "secret", donated_by=uid, extra={"billing": {"active": True}})
    src = nanogpt.NanoGPTSource({"id": sid, "name": "NanoGPT"}, {}, [])
    model = "test/covered"
    record = {"subscription": True, "pricing": {"prompt": 2, "completion": 4}}
    monkeypatch.setattr(nanogpt, "cached_catalog", lambda: {"by_id": {model: record}})
    monkeypatch.setattr(nanogpt.pool_refresh, "start", lambda *a, **kw: None)
    monkeypatch.setattr(nanogpt.http_pool, "client", lambda *a: None)
    monkeypatch.setattr(pricing, "_listed_pool_models", set)

    async def serve(client, url, headers, payload, **kw):
        tokens = 1000 if "provider" not in payload else 2000
        return 200, {}, None, {"prompt_tokens": tokens}, {}

    monkeypatch.setattr(nanogpt, "openai_chat", serve)
    stamp = _ago(2)
    for pins in ([], ["only-provider"]):
        nanogpt.set_model_providers(uid, model, pins)
        result = asyncio.run(src.chat({"model": model, "messages": []}, user_id=uid))
        assert result.credential_id == cred
        db.record_usage(uid, sid, cred, model, result.usage, stamp)
    assert pricing.auto_price() == [f"nanogpt/{model}"]
    record["subscription"] = False
    for period in ("6h", "24h", "all"):
        all_costs = stats.usage_analytics(uid, provider="nanogpt", range_id=period)
        assert (all_costs["summary"]["subscription_cost"], all_costs["summary"]["paid_cost"]) == (2000, 4000)
        assert [p["id"] for p in all_costs["providers"]] == ["nanogpt"]
        plan = stats.usage_analytics(uid, provider="nanogpt", range_id=period, include_paid=False)
        assert plan["summary"]["tokens"] == 1000 and len(plan["recent"]) == 1
        assert sum(h[1] for h in plan["activity"]) == 1000
    assert rollup_drift() == {}


def test_legacy_mixed_provider_is_filtered_before_the_recent_limit(fresh_db, monkeypatch):
    monkeypatch.setattr(nanogpt, "catalog_record", lambda model: {"subscription": model == "covered"})
    uid = user()
    for hours, model in [(2, "covered"), (1, "paid")]:
        for _ in range(25):
            db.record_usage(uid, None, None, model, {"prompt_tokens": 10}, _ago(hours), provider="nanogpt")
    recent = stats.usage_analytics(uid, include_paid=False)["recent"]
    assert [r["model"] for r in recent] == ["covered"] * 25


def test_long_model_prefixes_group_together_on_the_edges_and_in_the_rebuild(fresh_db):
    prefix = "m" * 512
    uid = user()
    for hours, tail in [(0, "a"), (2, "a"), (2, "b")]:
        db.record_usage(uid, None, None, prefix + tail, {"prompt_tokens": 10}, _ago(hours), provider="zai")
    assert rollup_drift() == {}
    with db.tx() as conn:
        rebuild.apply(conn)
    assert rollup_drift() == {}
    for period in ("6h", "24h", "all"):
        (model,) = stats.usage_analytics(uid, range_id=period)["models"]
        assert (model["name"], model["tokens"]) == (prefix, 30)
