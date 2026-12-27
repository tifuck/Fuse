"""RouterPlus Pass is selected manually; only recorded Pass requests are included."""

from app import accounts, db
from app.plan_usage import catalog, reports, views
from tests.core.auth._support import sign_in, web_client
from tests.core.usage._support import source, user
from ._support import account, at, event, read


def test_pass_allowances_are_published_not_detected_or_measured(fresh_db):
    catalog.ensure_seed()
    uid, cred = account("routerplus")
    read(cred, {"plan_type": "pass_max", "credit_usage_percent": 50})
    page = views.page(uid, False)
    assert [(p["tier"], p["label"], p["monthly_usd"], p["published_monthly_usd"]) for p in page["catalog"]
            if p["provider"] == "routerplus"] == [
        ("pass", "Pass", 5, 125), ("pass_plus", "Pass Plus", 10, 260), ("pass_max", "Pass Max", 50, 1500)]
    (key,) = page["accounts"]
    assert key["plan"]["plan_id"] is key["plan"]["monthly_usd"] is key["plan"]["published_monthly_usd"] is None
    assert not key["plan"]["detected"] and not key["windows"] and not page["tiers"]
    assert not db.fetchone("SELECT id FROM credential_plans WHERE credential_id=?", (cred,))


def test_owners_and_admins_can_select_a_pass_before_any_readings(fresh_db):
    catalog.ensure_seed()
    uid, admin = user(), user("admin@core.test", admin=True)
    sid = source("routerplus")
    personal = accounts.add_credential(sid, "OAuth", "test", donated_by=uid)
    site = accounts.add_credential(sid, "Site", "test")
    with web_client() as client:
        sign_in(client, uid)
        page = client.get("/plans.json?view=compare").json()
        assert [a["id"] for a in page["accounts"]] == [personal]
        plans = {p["tier"]: p["id"] for p in page["catalog"] if p["provider"] == "routerplus"}
        assert client.post(f"/plans/account/{site}", json={"plan_id": plans["pass"]}).status_code == 404
        assert client.post(f"/plans/account/{personal}", json={"plan_id": plans["pass_plus"]}).status_code == 200
        sign_in(client, admin)
        assert {a["id"] for a in client.get("/plans.json").json()["accounts"]} == {personal, site}
        assert client.post(f"/plans/account/{site}", json={"plan_id": plans["pass_max"]}).status_code == 200
    totals = views.page(admin, True)["totals"]
    assert (totals["cost_usd"], totals["published_monthly_usd"]) == (60, 1760)
    db.execute("UPDATE credentials SET disabled=1 WHERE id=?", (site,))
    totals = views.page(admin, True)["totals"]
    assert (totals["cost_usd"], totals["published_monthly_usd"]) == (10, 260)


def test_pass_debits_count_before_price_sync_and_survive_plan_corrections(fresh_db):
    catalog.ensure_seed()
    uid, cred = account("routerplus")
    with db.tx() as conn:
        pid = catalog.match(conn, "routerplus", "pass")
    catalog.set_account(cred, plan_id=pid, price_micros=None, period_months=1, fuse_only=False)
    full = "deepseek/deepseek-v4.1-flash-1214"
    events = [("routerplus:subscription", full, 0), ("routerplus:subscription", full, 300),
              ("routerplus:paid", full, 40), ("routerplus", full, 300), ("", full, 300),
              ("routerplus:subscription", "deepseek-v4.1-flash-1214", 300)]
    for t, (lane, model, estimate) in enumerate(events):
        event(uid, cred, t, estimate, model=model, output=0, priced=int(estimate > 0))
        db.execute("UPDATE usage_events SET source_type=?, reported_cost_micros=? WHERE credential_id=? AND created_at=?",
                   (lane, estimate or 300, cred, at(t)))
    page = views.page(uid, False)
    (key,) = page["accounts"]
    assert key["plan"]["published_monthly_usd"] == 125 and not key["month"]["unpriced"]
    assert key["month"]["realized_usd"] == page["totals"]["realized_usd"] == 0.0006
    assert key["month"]["realized_month_usd"] is key["month"]["available_usd"] is None
    assert page["totals"]["possible_usd"] is page["totals"]["realized_per_dollar"] is page["totals"]["utilization"] is None
    detail = views.account(uid, False, cred, at(0), at(6))
    assert not detail["windows"] and not detail["cycles"] and not detail["fetchable"]
    used = detail["usage"]["totals"]
    assert (used["requests"], used["tokens"], used["cost_usd"], used["unpriced"]) == (2, 2000, 0.0006, 0)
    assert sum(h[1] for h in detail["hourly"]) == 0.0006
    assert reports.breakdown(cred, at(0), at(6))["totals"]["requests"] == len(events)
    catalog.set_account(cred, plan_id=None, price_micros=5_000_000, period_months=1, fuse_only=False)
    totals = views.page(uid, False)["totals"]
    assert totals["cost_usd"] == 0 and totals["published_monthly_usd"] is None
    assert totals["realized_usd"] == 0.0006
