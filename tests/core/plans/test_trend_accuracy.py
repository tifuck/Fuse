"""History compares the same measured workload and period, not other donors' details."""

import json

import pytest

from app import db
from app.plan_usage import catalog, views
from tests.core.plans._support import account, at, event, reading
from tests.core.plans.test_views_accuracy import DAY, WEEK, _cycle, plan


def _series(plan, days=0):
    uid, _, pid = plan
    return views.history(uid, False, days)["tiers"][pid][0]["series"]


def test_subday_detail_needs_the_whole_observation(plan):
    uid, cred, _ = plan
    _cycle(plan, (2, 10, 1, 2))
    for offset, expected in ((0, 10), (1, None)):
        detail = views.account(uid, False, cred, at(2 * DAY + offset), at(2 * DAY + 90))
        assert detail["cycles"][0]["capacity_usd"] == expected


def test_clipped_coverage_uses_the_same_fraction_of_the_cycle(plan):
    _cycle(plan, (1, 80, 8, 1), (2, 10, 1, 1))
    _cycle(plan, (3, 10, 1, 1))
    assert _series(plan, 7)[0]["confidence"] == "medium"
    assert views.page(plan[0], False, 7)["tiers"][0]["windows"]["7d"]["confidence"] == "medium"


@pytest.mark.parametrize("flag", ["unmetered", "offsite_pct", "events"])
def test_history_downgrades_poor_coverage_or_sparse_requests(plan, flag):
    for day in range(1, 5):
        _cycle(plan, (day, 50, 5, 1))
    assert _series(plan)[0]["confidence"] == "high"
    db.execute(f"UPDATE quota_cycles SET {flag}=1 WHERE credential_id=?", (plan[1],))
    assert _series(plan)[0]["confidence"] == "low"


def test_legacy_summaries_cannot_establish_high_confidence(plan):
    for day in range(1, 5):
        _cycle(plan, (day, 50, 5, 1))
    db.execute("UPDATE quota_cycles SET parts='[]', events=0 WHERE credential_id=?", (plan[1],))
    assert _series(plan)[0]["confidence"] == "medium"


def test_public_history_hides_promo_and_private_workload_details(plan):
    uid, _, pid = plan
    for day in (1, 2, 6, 7):
        _cycle(plan, (day, 10, 1, 2), model="private-model" if day < 5 else "other-model",
               long_cost=0 if day < 5 else 1_000_000)
    owner = _series(plan)[0]
    assert owner["points"][0]["factor"] == 2
    assert "Long prompt share changed" in owner["trend"]["usd"]["caution"]
    public = views.history(uid + 1, False)["tiers"][pid][0]
    (total,) = public["series"]
    assert "Workload changed" in total["trend"]["usd"]["caution"]
    assert not any(s in json.dumps(public) for s in ("factor", "private-model", "other-model", "Model mix", "Long prompt"))


@pytest.mark.parametrize("change", ["price", "cap"])
def test_disjoint_periods_or_meter_lifetimes_have_no_direction(plan, change):
    _, cred, pid = plan
    if change == "price":
        catalog.set_account(cred, plan_id=pid, changed_at=at(4 * DAY), price_micros=0, period_months=1, fuse_only=True)
    else:
        for day, cap in ((1, 100), (4, 200)):
            reading(cred, day * DAY, [{"k": "7d", "span": WEEK, "pct": 10, "cap": cap}])
    for day in (1, 2, 6, 7):
        _cycle(plan, (day, 10, day, 1))
    for t in _series(plan)[0]["trend"].values():
        assert t["percent"] is t["before"] is t["after"] is None
        assert "No shared plan period" in t["caution"]


def test_small_daily_movements_accumulate_without_unmatched_costs(plan):
    for day in (1, 2, 6, 7):
        _cycle(plan, (day, 4, 1 if day < 5 else 2, 1))
    _cycle(plan, (8, 0, 100, 1))
    trend = _series(plan)[0]["trend"]["usd"]
    assert (trend["before"], trend["after"], trend["percent"]) == (25, 50, 100)


def test_small_cycles_can_support_a_trend_without_changing_comparable_rates(plan):
    for day in (1, 7):
        _cycle(plan, (day, 10, 1, 1))
    for day in (2, 3, 5, 6):
        _cycle(plan, (day, 4, 1 if day < 4 else 2, 1))
    cap = views.page(plan[0], False)["tiers"][0]["windows"]["7d"]
    for series in _series(plan):
        assert series["usd"] == cap["usd"] == 10
        assert series["tokens"] == cap["tokens"]["input"] == 10000
        assert series["confidence"] == cap["confidence"] == "medium"
        assert [p["usd"] for p in series["points"]] == [10, 10]
        assert series["trend"]["usd"]["percent"] == 66.7
        assert "Includes small samples not plotted" in series["trend"]["usd"]["caution"]


def test_shared_accounts_with_shifting_quota_weights_warn_without_identifying_donors(plan):
    uid, _, pid = plan
    other = (*account(), pid)
    for day in (1, 2, 3, 6, 7, 8):
        pct = 30 if day < 5 else 10
        _cycle(plan, (day, pct, 2, 1))
        _cycle(other, (day, 40 - pct, 2, 1))
    public = _series(plan)[0]["trend"]
    admin = views.history(uid, True)["tiers"][pid][0]["series"][0]["trend"]
    for unit in ("usd", "tokens"):
        assert public[unit]["caution"] == "Workload changed"
        assert admin[unit]["caution"] == "Account weights changed"


def test_unknown_model_and_divergent_metrics_warn_even_when_samples_are_large(plan):
    for day in (1, 2, 3, 6, 7, 8):
        _cycle(plan, (day, 20, 1 if day < 5 else 2, 1), model="", tok=[2000 if day < 5 else 1000, 0, 0, 0])
    (series,) = _series(plan)
    for t in series["trend"].values():
        assert "Limited evidence" in t["caution"] and "diverge" in t["caution"]


def test_weekly_model_cap_requires_consistent_known_spans(plan):
    for day, span in enumerate((None, WEEK, WEEK + 1), 1):
        _cycle(plan, (day, 10, 1, 1), model="claude-fable-5-2", span=span)
        assert _series(plan)[1].get("share") == (0.5 if span == WEEK else None)


def test_first_half_day_on_new_price_uses_elapsed_time(plan):
    uid, cred, pid = plan
    catalog.set_account(cred, plan_id=pid, changed_at=at(8 * DAY), price_micros=20_000_000, period_months=1, fuse_only=False)
    event(uid, cred, 8 * DAY, 1_000_000)
    assert views.page(uid, False, 7)["accounts"][0]["month"]["realized_month_usd"] == 60.88


def test_confirmed_idle_reset_is_credit_not_unclean_usage(plan):
    uid, cred, _ = plan
    _cycle(plan, (1, 50, 5, 1))
    _cycle(plan, (3, 0, 0, 1))
    db.execute("""UPDATE quota_cycles SET clean=0, events=0, parts='[]', start_kind='reset', reset_pct=50
                  WHERE credential_id=? AND pct_total=0""", (cred,))
    assert views.page(uid, False)["accounts"][0]["month"]["bonus_usd"] == 5
    db.execute("UPDATE quota_cycles SET events=1 WHERE credential_id=? AND pct_total=0", (cred,))
    assert views.page(uid, False)["accounts"][0]["month"]["bonus_usd"] == 0
