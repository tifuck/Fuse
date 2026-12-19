"""Per-request billing follows the lane that paid for the request."""
from app import accounts, db, pricing, proxy, stats
from app.plan_usage import cycles, reports, views
from scripts import rebuild_usage_rollups
from tests.core.plans._support import account, at, epoch, reading
from ._support import api_key, cost_sums, rollup_drift, source, user


def test_credential_can_start_disabled_without_changing_the_default(fresh_db):
    uid, sid = user(), source("zai")
    accounts.add_credential(sid, "regular", "test", {}, uid)
    accounts.add_credential(sid, "sample", "test", {}, uid, disabled=True)
    rows = db.fetchall("SELECT label, disabled FROM credentials WHERE donated_by=? ORDER BY id", (uid,))
    assert [(r["label"], r["disabled"]) for r in rows] == [("regular", 0), ("sample", 1)]


def test_opencode_go_balance_is_paid_across_rollups_and_repricing(fresh_db, monkeypatch):
    uid, cred = account("opencode_go")
    key = api_key(uid)
    window = {"k": "7d", "span": 604800, "reset": epoch(7 * 1440)}
    reading(cred, 0, [{**window, "pct": 0}])
    for i, (lane, cost) in enumerate([("go-plus", 0), ("balance", 0.002)], 1):
        usage = proxy.usage_from_obj({"usage": {"prompt_tokens": 1000, "cost": cost,
                                               "opencode": {"billing_source": lane, "list_cost": 0.001}}})
        db.record_usage(uid, None, cred, "m", usage, at(i), key_id=key, provider="opencode_go")
    reading(cred, 5, [{**window, "pct": 10}])
    db.save_model_price("zai", "m", 1_000_000, None, 0, None)
    monkeypatch.setattr(pricing, "_listed_pool_models", set)
    assert pricing.auto_price() == ["opencode_go/m"]
    db.save_model_price("opencode_go", "m", 3_000_000, None, 0, None)
    assert rollup_drift() == {}
    with db.tx() as conn:
        rebuild_usage_rollups.apply(conn)
    assert rollup_drift() == {} and set(cost_sums().values()) == {3000}
    data = stats.usage_analytics(uid, range_id="all", provider="opencode_go")
    assert (data["summary"]["paid_cost"], data["summary"]["subscription_cost"]) == (2000, 1000)
    assert [r["id"] for r in data["providers"]] == ["opencode_go"]
    plan = stats.usage_analytics(uid, range_id="all", provider="opencode_go", include_paid=False)
    assert (plan["summary"]["tokens"], len(plan["recent"]), plan["recent"][0]["cost"]) == (1000, 1, 1000)
    cycles.build(cred)
    detail = views.account(uid, False, cred, at(0), at(6))
    assert detail["cycles"][0]["events"] == 1 and detail["usage"]["totals"]["cost_usd"] == 0.003
    assert reports.breakdown(cred, at(0), at(6))["totals"]["tokens"] == 2000
