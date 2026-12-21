"""The purchase comparison, history and account ledger use the same evidence."""

import json
from datetime import datetime, timezone

import pytest

from app import db
from app.plan_usage import catalog, views
from tests.core.plans import _support
from tests.core.plans._support import account, at, epoch, event, reading
from tests.core.usage._support import user

DAY = 1440
WEEK = 7 * 86400


@pytest.fixture
def plan(fresh_db, monkeypatch):
    monkeypatch.setattr(_support, "T0", datetime(2026, 12, 1, tzinfo=timezone.utc))
    monkeypatch.setattr(views.time, "time", lambda: epoch(8.5 * DAY))
    catalog.ensure_seed()
    uid, cred = account()
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "claude", "max", at(-30 * DAY))
    pid = db.fetchone("SELECT plan_id FROM credential_plans WHERE credential_id=?", (cred,))["plan_id"]
    return uid, cred, pid


def _cycle(plan, *days, k="7d", model="opus", closed=True):
    _, cred, pid = plan
    parts = [{"day": at(day * DAY)[:10], "pct": pct, "cost": usd * 1_000_000,
              "tok": [usd * 1000, 0, 0, 0], "mix": {model: [usd * 1_000_000, usd * 1000]},
              "requests": 10, "long_cost": 0, "uncertain": False,
              "offer": usd * (factor - 1) * 1_000_000, "factor": factor}
             for day, pct, usd, factor in days]
    cost = sum(p["cost"] for p in parts)
    pct = sum(p["pct"] for p in parts)
    db.execute("""INSERT INTO quota_cycles (credential_id, provider, plan_id, plan, k, reset_at, span,
                  start_at, end_at, computed_at, closed, clean, pct_total, pct_clean, cost_clean, tok_in,
                  model_mix, cost_offer, parts, events) VALUES (?, 'claude', ?, 'earlier-alias', ?, ?, ?,
                  ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?)""",
               (cred, pid, k, epoch((days[0][0] + 7) * DAY), WEEK, at(days[0][0] * DAY),
                at(days[-1][0] * DAY + 60), db.now(), int(closed), pct, pct, cost, cost // 1000,
                json.dumps({model: cost}), sum(p["offer"] for p in parts), json.dumps(parts), len(parts) * 10))


def test_utc_range_clips_cost_tokens_and_offer_inside_a_cycle(plan):
    uid, cred, pid = plan
    _cycle(plan, (1, 20, 20, 2), (2, 10, 2, 2))
    event(uid, cred, 2 * DAY - 1, 40_000_000)
    event(uid, cred, 2 * DAY, 4_000_000)
    page = views.page(uid, False, 7)
    acct = page["accounts"][0]
    assert (acct["month"]["realized_usd"], acct["month"]["offer_usd"]) == (4, 2)
    cap = acct["windows"][0]["capacity"]
    assert (cap["usd"], cap["tokens"]["input"], cap["mix"]) == (20, 20000, {"opus": 2_000_000})
    assert page["tiers"][0]["windows"]["7d"]["usd"] == 20
    series = views.history(uid, False, 7)["tiers"][pid][0]["series"][0]
    assert series["points"] == [{"day": at(2 * DAY)[:10], "usd": 20, "tokens": 20000, "factor": 2, "open": False}]
    detail = views.account(uid, False, cred, at(2 * DAY), at(9 * DAY))
    assert sum(hour[1] for hour in detail["hourly"]) == detail["usage"]["totals"]["cost_usd"] == 4
    assert (detail["cycles"][0]["capacity_usd"], detail["cycles"][0]["offer_usd"]) == (20, 2)


def test_current_return_uses_only_this_price_period_and_accepts_a_tier_alias(plan):
    uid, cred, pid = plan
    catalog.set_account(cred, plan_id=pid, price_micros=20_000_000, period_months=1, fuse_only=False, changed_at=at(6 * DAY))
    for day, usd in [(3, 9), (6, 1)]:
        _cycle(plan, (day, 10, usd, 1))
        event(uid, cred, day * DAY, usd * 1_000_000)
    acct = views.page(uid, False, 7)["accounts"][0]
    assert acct["windows"][0]["capacity"]["usd"] == 10
    m = acct["month"]
    assert (m["realized_usd"], m["current_usd"], m["realized_month_usd"]) == (10, 1, 12.176)
    assert m["realized_per_dollar"] == 0.609
    assert m["utilization"] == round(12.176 / m["available_usd"], 3)


def test_restored_meter_cannot_reuse_the_removed_limits_measurements(plan):
    uid, cred, pid = plan
    short = {"k": "5h", "span": 18000, "pct": 5, "reset": None}
    long = {"k": "7d", "span": WEEK, "pct": 10, "reset": epoch(10 * DAY)}
    reading(cred, 3 * DAY, [short, long])
    _cycle(plan, (3, 10, 9, 1))
    for day in (4, 5):
        reading(cred, day * DAY, [short])
    page = views.page(uid, False, 7)
    assert [w["k"] for w in page["accounts"][0]["windows"]] == ["5h"]
    assert all("7d" not in tier["windows"] for tier in page["tiers"])
    reading(cred, 6 * DAY, [short, long])
    _cycle(plan, (7, 10, 2, 1))
    page = views.page(uid, False, 7)
    weekly = next(w for w in page["accounts"][0]["windows"] if w["k"] == "7d")
    assert weekly["stale"] and weekly["pct"] is None
    assert page["tiers"][0]["windows"]["7d"]["usd"] == weekly["capacity"]["usd"] == 20
    assert views.history(uid, False, 7)["tiers"][pid][0]["series"][0]["usd"] == 55


def test_expired_reading_is_not_a_fresh_zero_and_detail_keeps_its_reset(plan):
    uid, cred, _ = plan
    minute = 8 * DAY + 690
    reading(cred, minute, [{"k": "5h", "span": 18000, "pct": 95, "reset": epoch(minute + 10)}])
    win = views.page(uid, False)["accounts"][0]["windows"][0]
    assert win["stale"] and win["pct"] is None
    detail = views.account(uid, False, cred, at(8 * DAY), at(9 * DAY))
    assert detail["windows"][0]["points"] == [[epoch(minute), 95, epoch(minute + 10)]]


def test_history_uses_quota_weighted_halves_and_does_not_name_other_donors_models(plan):
    uid, _, pid = plan
    for day, pct, usd in [(1, 10, 1), (2, 30, 9), (5, 20, 2), (7, 20, 3)]:
        _cycle(plan, (day, pct, usd, 1), model="claude-fable-5-2", closed=day != 7)
    _cycle(plan, (1, 10, 1, 1), k="m:seven_day_fable", model="claude-fable-5-2")
    meter = next(w for w in views.history(uid, False)["tiers"][pid] if w["k"] == "7d")
    assert meter["series"][1]["share"] == 0.5
    for series in [*meter["series"], *meter["accounts"][0]["series"]]:
        usd, tokens = series["trend"]["usd"], series["trend"]["tokens"]
        assert (usd["before"], usd["after"], usd["percent"]) == (25, 12.5, -50)
        assert (tokens["before"], tokens["after"], tokens["percent"]) == (25000, 12500, -50)
        assert (usd["from"], usd["split"], usd["through"]) == ("2026-12-02", "2026-12-05", "2026-12-08")
        assert "Provisional" in usd["caution"]
    other = user("outside@core.test")
    public = views.history(other, False)
    assert public["tiers"][pid][0]["series"] == meter["series"][:1]
    assert "fable" not in json.dumps([public, views.page(other, False)])


def test_recent_tail_keeps_its_date_and_sparse_halves_have_no_trend(plan):
    uid, _, pid = plan
    _cycle(plan, (1, 20, 2, 1), (2, 10, 1, 1), (3, 10, 1, 1), (7, 10, 1, 1), (8, 2, 1, 2), closed=False)
    series = views.history(uid, False)["tiers"][pid][0]["series"][0]
    assert "trend" not in series
    assert series["points"][-1]["day"] == at(8 * DAY)[:10]
    assert series["points"][-1]["factor"] == 0


def test_no_readings_keeps_dated_historical_fallback(plan):
    uid, _, _ = plan
    _cycle(plan, (-20, 20, 2, 1))
    (tier,) = views.page(uid, False, 7)["tiers"]
    assert tier["historical"] and tier["limited"] and tier["measured_through"] == at(-20 * DAY + 60)
    assert tier["windows"]["7d"]["usd"] == 10
