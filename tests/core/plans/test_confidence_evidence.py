"""Grade only the quota and billing evidence behind the displayed rate."""

import pytest

from app import db
from app.plan_usage import catalog, cycles, estimates, views
from tests.core.auth._support import sign_in, web_client

from . import _support
from ._support import account, at, epoch, event, reading
from .test_metering_accuracy import _event, _measure, _point
from .test_models_accuracy import DAY, OPUS, WEEK, _caps, _cycle
from .test_views_accuracy import DAY as MINUTES_PER_DAY, _cycle as save_cycle, plan


@pytest.mark.parametrize("lost,grade", [(2, "high"), (12, "high"), (12.5, "high"), (13, "low")])
def test_excluded_rises_count_once_against_coverage_not_against_the_rate(lost, grade):
    rows = []
    for day in range(4):
        start = day * WEEK
        points = [_point(start + t, pct) for t, pct in ((0, 0), (20, 25), (30, 25 + lost), (50, 50 + lost))]
        events = [_event(start + t) for t in (1, 2, 3, 4, 5, 31, 32, 33, 34, 35)]
        if day % 2:
            events.insert(5, _event(start + 25, cost=0, total_tokens=0, request_status="failed"))
        rows.append({**_measure(points, events), "k": "7d", "span": WEEK, "rolling": False})
    assert rows[0]["offsite_pct"] == lost and rows[1]["unmetered"] == 1
    caps = _caps(rows)
    cap = caps["7d"]
    assert cap["usd"] == 0.02 and cap["confidence"] == grade
    assert cap["matched_share"] == pytest.approx(50 / (50 + lost))
    reasons = set()
    assert estimates.project(rows, caps, estimates._spans(rows), "claude", "max", reasons=reasons)[2] == grade
    assert reasons == ({"coverage"} if grade == "low" else set())
    assert estimates._by_model(rows, estimates._spans(rows), "claude", "max")[0]["confidence"] == grade


def test_a_quantified_gap_on_a_loose_limit_does_not_grade_the_month():
    rows = [_cycle(50, {OPUS: 3.5}, day=d) for d in range(1, 5)]
    rows.append({**_cycle(50, {OPUS: 5}, "1d", DAY), "offsite_pct": 30, "pct_total": 80})
    caps = _caps(rows)
    assert caps["1d"]["confidence"] == "low"
    reasons = set()
    value, _, grade = estimates.project(rows, caps, estimates._spans(rows), "claude", "max", reasons=reasons)
    assert (value, grade, reasons) == (30_440_000, "high", set())


def test_one_long_window_can_support_an_estimate_from_separate_days(plan):
    uid, cid, pid = plan
    save_cycle(plan, (1, 20, 2, 1), (3, 10, 1, 1), (6, 20, 2, 1), k="30d", span=30 * DAY)
    db.execute("UPDATE quota_cycles SET pct_total=55, offsite_pct=5, unmetered=1, events=31 WHERE credential_id=?", (cid,))
    with web_client() as client:
        sign_in(client, uid)
        page = client.get("/plans.json?days=7").json()
        (tier,) = client.get("/plans.json?days=7&view=compare").json()["tiers"]
        assert page["tiers"] == [tier]
    assert tier["confidence"] == page["accounts"][0]["month"]["confidence"] == "medium"
    assert tier["reasons"] == ["sparse"] and not tier["limited"]
    assert tier["possible_usd"] == round(10 * 30.44 / 30, 4)
    assert views.history(uid, False, 7)["tiers"][pid][0]["series"][0]["confidence"] == "medium"
    assert not {"matched_share", "sample_days"} & tier["windows"]["30d"].keys()
    window = page["accounts"][0]["windows"][0]["capacity"]
    assert window["matched_share"] == pytest.approx(50 / 55) and window["sample_days"] == 2


def test_one_day_or_a_tiny_second_read_is_still_sparse(plan):
    save_cycle(plan, (1, 50, 5, 1), (3, 1, 1, 1), k="30d", span=30 * DAY)
    (tier,) = views.page(plan[0], False, compare_only=True)["tiers"]
    assert tier["confidence"] == "low" and tier["reasons"] == ["sparse"]


@pytest.mark.parametrize("provider,tier", [("opencode_go", "go"), ("nanogpt", "pro")])
def test_billing_caution_follows_retained_untagged_usage_not_the_provider(fresh_db, monkeypatch, provider, tier):
    monkeypatch.setattr(_support, "T0", _support.T0.replace(hour=0, minute=0, second=0))
    catalog.ensure_seed()
    uid, cred = account(provider)
    with db.tx() as conn:
        catalog.note_plan(conn, cred, provider, tier, at(-30 * MINUTES_PER_DAY))
    db.save_model_price(provider, "m", 1_000_000, None, 0, None)
    for week in range(-3, 1):
        start = 7 * week * MINUTES_PER_DAY
        meter = {"k": "7d", "span": WEEK, "reset": epoch(start) + WEEK}
        reading(cred, start, [{**meter, "pct": 0}], plan=tier)
        for i in range(1, 7):
            usage = {"prompt_tokens": 1000, "usage_status": "complete", "billing_lane": "paid" if i == 6 else "subscription"}
            db.record_usage(uid, None, cred, "m", usage, at(start + i), provider=provider)
        reading(cred, start + 10, [{**meter, "pct": 50}], plan=tier)
    cycles.build(cred, full=True)
    page = views.page(uid, False)
    (t,) = page["tiers"]
    assert t["windows"]["7d"]["usd"] == 0.01
    assert (t["confidence"], t["limited"], t["reasons"]) == ("high", False, [])
    assert not page["accounts"][0]["month"]["reasons"]
    assert views.history(uid, False)["tiers"][t["plan_id"]][0]["series"][0]["confidence"] == "high"
    event(uid, cred, 7, 1000)
    cycles.build(cred, full=True)
    (t,) = views.page(uid, False, compare_only=True)["tiers"]
    assert t["limited"] and "mixed" in t["reasons"]
    assert "ledger" in views.page(uid, False)["accounts"][0]["month"]["reasons"]
