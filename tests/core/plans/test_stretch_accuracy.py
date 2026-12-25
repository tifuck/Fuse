"""Keep cost, quota and evidence quality together across poll boundaries."""

import json

from .test_metering_accuracy import DAY, _event, _measure, _point


def test_midnight_cannot_split_a_single_meter_movement():
    events = [_event(DAY - 1, 50_000_000, model="a"), _event(DAY + 1, 1_000_000, model="b")]
    m = _measure([_point(0, 0), _point(DAY + 2, 20)], events)
    (part,) = json.loads(m["parts"])
    assert (part["from_day"], part["day"]) == ("2026-01-05", "2026-01-06")
    assert part["cost"] / 10_000 / part["pct"] == 255
    assert part["mix"] == {"a": [50_000_000, 1100], "b": [1_000_000, 1100]}
    assert part["tok"] == [1800, 200, 0, 200] and part["requests"] == 2
    assert part["uncertain"] and part["uncertain_pct"] == 20


def test_flat_days_roll_forward_to_a_matched_rise_but_never_back_into_an_earlier_rate():
    points = [_point(0, 0)] + [_point(i * DAY + 10, pct) for i, pct in enumerate((10, 10, 10, 30, 30))]
    events = [_event(i * DAY + 5, cost) for i, cost in enumerate((1000, 2000, 3000, 4000))]
    events.append(_event(4 * DAY + 5, 5000, gain=2))
    m = _measure(points, events)
    assert (m["cost_total"], m["cost_clean"], m["cost_offer"]) == (15_000, 10_000, 0)
    assert [(p["from_day"], p["day"], p["cost"], p["pct"]) for p in json.loads(m["parts"])] == [
        ("2026-01-05", "2026-01-05", 1000, 10), ("2026-01-06", "2026-01-08", 9000, 20)]
    assert not m["complete"]


def test_flat_cost_cannot_claim_an_idle_rise_or_carry_through_it():
    points = [_point(0, 0), _point(10, 0), _point(20, 25), _point(30, 30)]
    m = _measure(points, [_event(5, 9000, gain=2), _event(25)])
    assert (m["offsite_pct"], m["pct_clean"], m["cost_clean"], m["cost_offer"]) == (25, 5, 1000, 0)


def test_continuously_busy_account_keeps_priced_stretches_before_cap():
    points = [_point(i * 10, pct, i, busy=1) for i, pct in enumerate((0, 15, 25, 40, 60, 100))]
    events = [_event(5), _event(15, 2000), _event(25, 9000, pricing_known=0), _event(35, 3000),
              _event(45, 50_000, gain=2)]
    m = _measure(points, events)
    assert (m["cost_total"], m["cost_clean"], m["cost_offer"], m["pct_clean"]) == (65_000, 6000, 0, 45)
    assert not m["complete"] and json.loads(m["parts"])[0]["uncertain_pct"] == 45


def test_busy_reading_waits_one_poll_for_missing_completions_not_the_entire_cycle():
    points = [_point(0, 0), _point(10, 15, 2, busy=1), _point(20, 15, 2, busy=1),
              _point(30, 30, 3, busy=1), _point(40, 100, 4)]
    m = _measure(points, [_event(5), _event(15), _event(25, 9000, pricing_known=0), _event(35)])
    assert (m["pct_clean"], m["cost_clean"], m["offsite_pct"]) == (15, 2000, 0)


def test_only_affected_points_on_the_affected_day_have_uncertain_weight():
    points = [_point(0, 0), _point(10, 10), _point(DAY + 10, 15), _point(DAY + 20, 35), _point(2 * DAY + 10, 55)]
    events = [_event(5), _event(DAY - 5), _event(DAY + 5), _event(DAY + 15), _event(2 * DAY + 5)]
    parts = json.loads(_measure(points, events)["parts"])
    assert [(p["from_day"], p["day"], p["pct"], p["uncertain"], p["uncertain_pct"]) for p in parts] == [
        ("2026-01-05", "2026-01-05", 10, False, 0), ("2026-01-05", "2026-01-06", 5, True, 5),
        ("2026-01-06", "2026-01-06", 20, False, 0), ("2026-01-07", "2026-01-07", 20, False, 0)]


def test_unknown_promo_eligibility_excludes_the_whole_stretch_not_other_days():
    def gain(model, when, *, tier, window):
        return 2 if model == "promo" else 1

    def uncertain(model, when, *, tier, window):
        return (model, when, tier, window) == ("promo", "2026-01-06T00:00:16Z", "pro", "7d")

    gain.uncertain = uncertain
    points = [_point(0, 0), _point(10, 10), _point(DAY + 10, 20), _point(DAY + 20, 50)]
    events = [_event(5, 2000, model="promo"), _event(DAY + 5), _event(DAY + 15, 3000),
              _event(DAY + 16, 4000, model="promo")]
    m = _measure(points, events, gain_at=gain)
    assert (m["cost_total"], m["cost_clean"], m["cost_offer"], m["pct_clean"]) == (10_000, 2000, 1000, 20)
    before, affected = json.loads(m["parts"])
    assert not before["uncertain"] and affected["uncertain"] and not m["complete"]
    assert affected["requests"] == 1 and not affected["offer"]
