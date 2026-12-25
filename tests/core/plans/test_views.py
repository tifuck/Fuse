"""Who sees which accounts, and provider reports lined up with Fuse's figures."""

import json

from app import db
from app.plan_usage import catalog, cycles, reports, views
from tests.core.plans._support import account, at, epoch, event, reading
from tests.core.usage._support import user


def _measured(uid, cred, cost):
    week = lambda pct: [{"k": "7d", "span": 7 * 86400, "pct": pct, "reset": epoch(7 * 24 * 60)}]
    reading(cred, -60, [{"k": "7d", "span": 7 * 86400, "pct": 50.0, "reset": epoch(0)}])
    event(uid, cred, 30, cost)
    reading(cred, 60, week(5.0), invokes=1)
    event(uid, cred, 90, cost)
    reading(cred, 120, week(25.0), invokes=2)
    cycles.build(cred)


def test_users_see_their_own_accounts_and_every_tier(fresh_db):
    catalog.ensure_seed()
    me = user("me@core.test")
    _, mine = account(uid=me)
    other, theirs = account(uid=user("other@core.test"))
    _measured(me, mine, 1_000_000)
    _measured(other, theirs, 3_000_000)
    pro = db.fetchone("SELECT id FROM sub_plans WHERE provider='claude' AND tier='pro'")["id"]
    db.execute("UPDATE quota_cycles SET plan_id=?", (pro,))
    page = views.page(me, False, 30)
    assert [a["id"] for a in page["accounts"]] == [mine]
    (tier,) = page["tiers"]
    assert tier["accounts"] == 2 and tier["windows"]["7d"]["usd"] == 16.0
    assert {a["id"] for a in views.page(me, True, 30)["accounts"]} == {mine, theirs}
    assert views.account(me, False, theirs, at(0), at(10_000)) is None


def test_a_tier_nobody_measured_in_the_range_keeps_its_last_figures_dated(fresh_db):
    catalog.ensure_seed()
    me = user("me@core.test")
    _, mine = account(uid=me)
    _measured(me, mine, 1_000_000)
    pro = db.fetchone("SELECT id FROM sub_plans WHERE provider='claude' AND tier='pro'")["id"]
    db.execute("UPDATE quota_cycles SET plan_id=?", (pro,))
    (recent,) = views.page(me, False, 30)["tiers"]
    assert recent["measured_through"] is None
    # The same cycles months back: an account that upgraded away from Pro long ago.
    db.execute("UPDATE quota_cycles SET start_at='2026-01-01T00:00:00Z', end_at='2026-01-02T00:00:00Z'")
    (dated,) = views.page(me, False, 30)["tiers"]
    assert dated["measured_through"] == "2026-01-02T00:00:00Z" and dated["windows"] == recent["windows"]


def test_tier_figures_carry_no_donor_usage_except_for_admins(fresh_db):
    catalog.ensure_seed()
    donor, theirs = account(uid=user("donor@core.test"))
    _measured(donor, theirs, 3_000_000)
    pro = db.fetchone("SELECT id FROM sub_plans WHERE provider='claude' AND tier='pro'")["id"]
    db.execute("UPDATE quota_cycles SET plan_id=?", (pro,))
    me = user("me@core.test")
    (tier,) = views.page(me, False, 30)["tiers"]
    week = tier["windows"]["7d"]
    assert week["usd"] == 24.0 and not {"mix", "spread", "pct_measured", "cycles"} & set(week)
    (tier,) = views.page(me, True, 30)["tiers"]
    assert tier["windows"]["7d"]["mix"] == {"m": 6_000_000}


def test_a_report_figure_that_is_not_finite_is_not_reported(fresh_db):
    uid, cred = account("opencode_go")
    rid = reports.save(cred, uid, at(0), at(60), {"requests": 3, "tokens": "nan", "cost_usd": "inf"},
                       [{"model": "kimi-k3.1-pro", "input": "1e400", "output": "-inf"}])
    report = db.fetchone("SELECT * FROM provider_reports WHERE id=?", (rid,))
    totals, (model,) = json.loads(report["totals"]), json.loads(report["models"])
    assert (totals["requests"], totals["tokens"], totals["cost_usd"]) == (3, None, None)
    assert model["input"] is None and model["output"] is None


def test_a_provider_report_meets_fuse_figures_by_model(fresh_db):
    uid, cred = account("opencode_go")
    event(uid, cred, 10, 1_280_000, model="opencode_go/kimi-k3.1-pro", prompt=3_700_000, cached=3_500_000, output=15_500)
    rid = reports.save(cred, uid, at(0), at(60), {"requests": 1, "cost_usd": "1.20"},
                       [{"model": "kimi-k3.1-pro", "input": 203_400, "cache_read": 3_500_000, "output": 15_500, "cost_usd": 1.2}])
    report = db.fetchone("SELECT * FROM provider_reports WHERE id=?", (rid,))
    got = reports.compare(report, reports.breakdown(cred, at(0), at(60)))
    (row,) = got["models"]
    assert row["matched"] and row["input"]["fuse"] == 200_000 and row["input"]["pct"] == -1.7
    assert row["cache_read"]["diff"] == 0 and got["totals"]["cost_usd"]["diff"] == 0.08
    assert json.loads(report["totals"])["cache_read"] is None


def test_use_follows_the_range_and_scales_to_a_month(fresh_db, monkeypatch):
    # The fixture origin is three days before collection, not test execution.
    monkeypatch.setattr(views.time, "time", lambda: epoch(3 * 24 * 60))
    uid, cred = account()
    catalog.set_account(cred, plan_id=None, price_micros=20_000_000, period_months=1, fuse_only=False)
    db.execute("UPDATE credentials SET created_at=? WHERE id=?", (at(-30 * 24 * 60), cred))
    event(uid, cred, 0, 7_000_000)
    event(uid, cred, -10 * 24 * 60, 50_000_000)
    week, month = views.page(uid, False, 7), views.page(uid, False, 30)
    assert week["totals"]["realized_usd"] == 7.0 and month["totals"]["realized_usd"] == 57.0
    assert week["totals"]["realized_per_dollar"] == 1.522 and month["totals"]["realized_per_dollar"] == 2.892
    db.execute("UPDATE credentials SET created_at=? WHERE id=?", (at(-2 * 24 * 60), cred))
    assert views.page(uid, False, 7)["totals"]["realized_per_dollar"] == 2.131
    db.execute("UPDATE credentials SET created_at=? WHERE id=?", (db.now(), cred))
    assert views.page(uid, False, 7)["totals"]["realized_per_dollar"] == 3.551


def test_plans_compare_on_each_window_length_summed_over_metered_groups():
    cap = lambda usd, confidence: {"usd": usd, "confidence": confidence, "rolling": False,
                                   "tokens": {"input": 10, "cache_read": 0, "cache_write": 0, "output": 1}}
    got = views.by_window({"gemini:7d": cap(10.0, "high"), "claude_gpt:7d": cap(5.0, "low"), "5h": cap(2.0, "medium"),
                           "m:flash": cap(1.0, "high")})
    assert set(got) == {"7d", "5h"} and got["7d"]["usd"] == 15.0 and got["7d"]["confidence"] == "low"
    assert got["7d"]["tokens"]["input"] == 20 and got["7d"]["label"] == "Weekly"
    assert views.window_label("claude_gpt:7d") == "Claude Gpt weekly"

def test_a_plans_month_counts_the_tokens_of_the_window_that_sets_its_value():
    cap = lambda usd, n: {"usd": usd, "rolling": False, "tokens": {"input": n, "cache_read": 0, "cache_write": 0, "output": n // 10}}
    week = 7 * 86400
    usd, tokens = views._possible({"7d": cap(10.0, 7_000), "30d": cap(60.0, 99_000), "5h": cap(9.0, 5_000), "gemini:7d": cap(7.0, 700)},
                                  {"7d": week, "30d": 30 * 86400, "5h": 5 * 3600, "gemini:7d": week})
    assert usd == 73_925_714 and tokens["input"] == 33_484 and tokens["output"] == 3_348
    assert views._possible({"5h": cap(9.0, 5_000)}, {"5h": 5 * 3600}) == (None, None)


def test_an_upgraded_account_shows_the_capacity_of_its_current_plan(fresh_db):
    uid, cred = account()
    week = lambda pct: [{"k": "7d", "span": 7 * 86400, "pct": pct, "reset": epoch(7 * 24 * 60)}]
    reading(cred, -60, [{"k": "7d", "span": 7 * 86400, "pct": 50.0, "reset": epoch(0)}], plan="pro")
    event(uid, cred, 30, 1_000_000)
    reading(cred, 60, week(10.0), plan="pro", invokes=1)
    reading(cred, 120, week(5.0), plan="max", invokes=1)
    event(uid, cred, 150, 3_000_000)
    reading(cred, 180, week(15.0), plan="max", invokes=2)
    cycles.build(cred)
    db.execute("INSERT INTO credential_plans (credential_id, detected, started_at) VALUES (?,?,?)", (cred, "max", at(120)))
    (acct,) = views.page(uid, False, 30)["accounts"]
    (win,) = acct["windows"]
    assert win["capacity"]["usd"] == 30.0


def test_an_early_reset_is_bonus_quota_beside_the_plans_value(fresh_db):
    uid, cred = account("chatgpt")
    catalog.set_account(cred, plan_id=None, price_micros=20_000_000, period_months=1, fuse_only=False)
    week = lambda pct, reset_minutes=7 * 24 * 60: [{"k": "7d", "span": 7 * 86400, "pct": pct, "reset": epoch(reset_minutes)}]
    reading(cred, -60, week(90.0, 0))
    event(uid, cred, 30, 5_000_000)
    reading(cred, 60, week(50.0), invokes=1)
    event(uid, cred, 150, 1_000_000)
    reading(cred, 180, week(10.0, 120 + 7 * 24 * 60), invokes=2)
    cycles.build(cred)
    (acct,) = views.page(uid, False, 30)["accounts"]
    m = acct["month"]
    assert (m["bonus_resets"], m["bonus_usd"]) == (1, 5.0)
    assert m["possible_usd"] == round(10.0 * views.MONTH / (7 * 86400), 4) and m["available_usd"] > m["possible_usd"]
    assert m["utilization"] == round(m["realized_month_usd"] / m["available_usd"], 3)


def test_a_second_limit_of_one_length_binds_instead_of_adding_a_group():
    from app.plan_usage.windows import split_key

    assert [split_key(k) for k in ("7d", "gemini:7d", "7d:other", "gemini:7d:other", "plan:other")] == [
        ("", "7d"), ("gemini", "7d"), ("", "7d"), ("gemini", "7d"), ("", "plan")]
    cap = lambda usd: {"usd": usd, "rolling": False, "confidence": "high", "tokens": {"input": 10}}
    week = 7 * 86400
    usd, _ = views._possible({"7d": cap(10.0), "7d:other": cap(5.0)}, {"7d": week, "7d:other": week})
    assert usd == round(5.0 * 1e6 * views.MONTH / week)
    assert views.by_window({"7d": cap(10.0), "7d:other": cap(5.0)})["7d"]["usd"] == 5.0


def test_use_outside_fuse_is_never_more_than_all_of_it(fresh_db):
    uid, cred = account()
    week = lambda pct: [{"k": "7d", "span": 7 * 86400, "pct": pct, "reset": epoch(7 * 24 * 60)}]
    for i, pct in enumerate((0.0, 10.0, 8.0, 10.0, 8.0, 10.0)):
        reading(cred, 10 + 60 * i, week(pct))
    cycles.build(cred)
    (acct,) = views.page(uid, False, 30)["accounts"]
    assert acct["offsite_share"] == 1.0


def test_a_disabled_account_is_left_out_of_the_plan_totals(fresh_db):
    uid = user("totals@core.test")
    _, on = account(uid=uid)
    _, off = account(uid=uid)
    for cred in (on, off):
        catalog.set_account(cred, plan_id=None, price_micros=20_000_000, period_months=1, fuse_only=False)
    db.execute("UPDATE credentials SET disabled=1 WHERE id=?", (off,))
    assert views.page(uid, False, 30)["totals"]["cost_usd"] == 20.0
