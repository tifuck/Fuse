"""OpenCode Go's per-request list price and first-use five-hour window."""
from datetime import timedelta

import pytest

from app import db, proxy
from app.plan_usage import cycles, reports, views
from . import _support
from ._support import account, at, epoch, event, reading


def _five(pct, start=0):
    return [{"k": "5h", "span": 18000, "pct": pct, "reset": epoch(start + 300)}]


def _cycles(cred):
    cycles.build(cred)
    return db.fetchall("SELECT * FROM quota_cycles WHERE credential_id=? ORDER BY start_at", (cred,))


@pytest.mark.parametrize("hour, total_usd", [(12, 0.004), (8, 0.006)], ids=["off-peak", "peak"])
def test_go_list_cost_replaces_only_auto_estimates_on_covered_requests(fresh_db, monkeypatch, hour, total_usd):
    # Only the balance estimate doubles at weekday peak hours. Roll weekends
    # back to Friday so both cases stay inside the eight-day cycle rebuild.
    weekday = _support.T0 - timedelta(days=max(0, _support.T0.weekday() - 4))
    monkeypatch.setattr(_support, "T0", weekday.replace(hour=hour, minute=0, second=0))
    uid, cred = account("opencode_go")
    model = "deepseek-v4-pro"
    db.save_model_price("opencode_go", model, 2_000_000, None, 0, None, origin="auto")
    reading(cred, 0, _five(0))
    for t, lane in enumerate(("go-plus", "balance"), 1):
        usage = proxy.usage_from_obj({"usage": {"prompt_tokens": 1000, "cost": 0 if lane == "go-plus" else 0.003,
                                               "opencode": {"billing_source": lane, "list_cost": 0.001}}})
        db.record_usage(uid, None, cred, model, usage, at(t), provider="opencode_go")
    # Legacy Go events have a list cost but no billing lane.
    db.record_usage(uid, None, cred, model, {"prompt_tokens": 1000, "cost_micros": 1000}, at(3), provider="opencode_go")
    reading(cred, 4, _five(10))
    (cycle,) = _cycles(cred)
    assert (cycle["events"], cycle["cost_clean"]) == (2, 2000)
    plan = reports.breakdown(cred, at(0), at(5), plan_only=True)
    assert plan["totals"]["cost_usd"] == plan["models"][0]["cost_usd"] == plan["daily"][0]["cost_usd"] == 0.002
    assert reports.breakdown(cred, at(0), at(5))["totals"]["cost_usd"] == total_usd
    (acct,) = views.page(uid, False)["accounts"]
    assert acct["month"]["realized_usd"] == 0.002
    detail = views.account(uid, False, cred, at(0), at(5))
    assert sum(hour[1] for hour in detail["hourly"]) == 0.002
    assert detail["cycles"][0]["capacity_usd"] == 0.02
    db.save_model_price("opencode_go", model, 3_000_000, None, 0, None)
    assert _cycles(cred)[0]["cost_clean"] == 6000


@pytest.mark.parametrize("provider,origin,reported,expected", [
    ("opencode_go", "auto", 0, 0.002), ("opencode_go", "auto", None, 0.002),
    ("opencode_go", None, 1000, 0), ("opencode_go", "default", 1000, 0.002),
    ("opencode_zen", "auto", 1000, 0.002),
])
def test_other_plan_costs_keep_the_estimate(fresh_db, provider, origin, reported, expected):
    uid, cred = account(provider)
    if origin:
        db.save_model_price(provider, "m", 2_000_000, None, 0, None, origin=origin)
    db.record_usage(uid, None, cred, "m", {"prompt_tokens": 1000, "cost_micros": reported}, at(1), provider=provider)
    usage = reports.breakdown(cred, at(0), at(2), plan_only=True)
    assert (usage["totals"]["cost_usd"], usage["totals"]["unpriced"]) == (expected, int(origin is None))


def test_go_five_hours_start_with_first_use_even_when_it_still_reads_zero(fresh_db):
    uid, cred = account("opencode_go")
    for t in (-60, -45, -30, -15, -1):
        reading(cred, t, _five(0, start=t))
    assert not _cycles(cred)
    event(uid, cred, -0.5, 9000)
    event(uid, cred, 0, 1000)
    reading(cred, 1, _five(0))
    event(uid, cred, 2, 2000)
    reading(cred, 3, _five(0))
    event(uid, cred, 4, 3000)
    reading(cred, 5, _five(10))
    (cycle,) = _cycles(cred)
    assert (cycle["start_at"], cycle["reset_at"], cycle["rolling"]) == (at(0), epoch(300), 0)
    assert (cycle["events"], cycle["cost_clean"], cycle["pct_clean"]) == (3, 6000, 10)


def test_go_first_read_and_request_can_share_the_start_second(fresh_db):
    uid, cred = account("opencode_go")
    event(uid, cred, 0, 1000)
    reading(cred, 0, _five(10))
    event(uid, cred, 5, 2000)
    reading(cred, 10, _five(30))
    (cycle,) = _cycles(cred)
    assert (cycle["events"], cycle["cost_clean"], cycle["pct_clean"]) == (2, 3000, 30)


def test_go_first_read_mid_window_measures_only_the_observed_part(fresh_db):
    uid, cred = account("opencode_go")
    event(uid, cred, 0, 9000)
    reading(cred, 60, _five(35))
    event(uid, cred, 90, 1000)
    reading(cred, 120, _five(45))
    (cycle,) = _cycles(cred)
    assert (cycle["start_at"], cycle["reset_at"], cycle["pct_clean"], cycle["cost_clean"]) == (at(60), epoch(300), 10, 1000)


def test_go_cap_ends_counting_until_the_next_real_window(fresh_db):
    uid, cred = account("opencode_go")
    reading(cred, -10, _five(0, start=-10))
    event(uid, cred, 0, 1000)
    reading(cred, 20, _five(100))
    event(uid, cred, 30, 9000)
    reading(cred, 40, _five(100))
    reading(cred, 320, _five(0, start=320))
    event(uid, cred, 330, 2000)
    reading(cred, 340, _five(10, start=330))
    before, after = _cycles(cred)
    assert (before["end_at"], before["events"], before["cost_clean"]) == (at(20), 1, 1000)
    assert (after["start_at"], after["events"], after["cost_clean"]) == (at(330), 1, 2000)
