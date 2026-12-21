"""Only matched, retained usage prices the movements of a plan meter."""

import json

import pytest

from app.plan_usage import changes, cycles, metering, rules

START = cycles.ts("2026-01-05T00:00:00Z")
DAY = 86400


def _point(t, pct, invokes=0, busy=0):
    return cycles.Point(START + t, pct, START + 7 * DAY, None, invokes, busy, "pro", 7 * DAY)


def _event(t, cost=1000, prompt=1000, **extra):
    return {"created_at": cycles.iso(START + t), "estimated_cost_micros": cost, "pricing_known": 1,
            "model": "m", "tier": "pro", "count_request": 1, "request_status": "success", "usage_status": "complete",
            "prompt_tokens": prompt, "cached_tokens": 100, "cache_write_tokens": 0, "output_tokens": 100,
            "total_tokens": prompt + 100, "reasoning_tokens": 20, **extra}


def _measure(points, events, **cycle):
    return metering.measure({"points": points, "k": "7d", **cycle}, events,
                            [cycles.ts(e["created_at"]) for e in events], "claude")


@pytest.mark.parametrize("before", [10, 49, 50, 90])
def test_the_capped_tail_never_prices_the_window_or_earns_a_bonus(before):
    points = [_point(0, 0), _point(10, before), _point(20, 100)]
    m = _measure(points, [_event(5), _event(15, 200_000, gain=2)])
    assert (m["pct_clean"], m["cost_clean"], m["cost_offer"], m["cost_total"]) == (before, 1000, 0, 201_000)
    (part,) = json.loads(m["parts"])
    assert part["uncertain"] and part["requests"] == 1 and part["factor"] == 1


def test_only_an_isolated_fully_observed_request_from_zero_can_price_a_cap():
    points = [_point(0, 0), _point(10, 100)]
    m = _measure(points, [_event(5), _event(6, 5000, outside=True, gain=2)])
    assert (m["cost_clean"], m["cost_total"], m["cost_offer"]) == (1000, 6000, 0)
    assert not m["complete"] and json.loads(m["parts"])[0]["uncertain"]
    assert not _measure(points, [_event(5), _event(6)])["clean"]
    assert not _measure([_point(0, 70), points[1]], [_event(5)])["clean"]
    assert not _measure([points[0], _point(10, 100, busy=1)], [_event(5)])["clean"]


@pytest.mark.parametrize("bad", [{"pricing_known": 0}, {"usage_status": "partial"}, {"request_status": "failed"},
                                 {"total_tokens": 0, "request_status": "failed", "count_request": 0}])
def test_bad_traffic_disqualifies_its_stretch_not_the_week(bad):
    points = [_point(0, 0), _point(10, 10), _point(20, 50), _point(30, 55)]
    m = _measure(points, [_event(5), _event(15, 8000, gain=2), _event(16, 0, **bad), _event(25, 500)])
    assert (m["pct_clean"], m["cost_clean"], m["cost_total"], m["cost_offer"]) == (15, 1500, 9500, 0)
    (part,) = json.loads(m["parts"])
    assert part["requests"] == 2 and not part["offer"] and part["uncertain"]
    assert not m["complete"]


def test_no_bonus_from_a_flat_meter_followed_only_by_overflow():
    points = [_point(0, 0), _point(10, 0), _point(20, 100)]
    m = _measure(points, [_event(5, gain=2), _event(15, 200_000, gain=2)])
    assert (m["cost_total"], m["cost_clean"], m["cost_offer"], m["clean"]) == (201_000, 0, 0, 0)


@pytest.mark.parametrize("status", ["unknown", "partial"])
def test_missing_completion_status_never_qualifies_as_change_evidence(status):
    m = _measure([_point(0, 0), _point(10, 20)], [_event(t, usage_status=status) for t in range(1, 6)])
    assert not m["complete"] and changes.observation(m, 0, 10, 7 * DAY) is None


def test_five_percent_missing_is_an_estimate_not_change_evidence():
    events = [_event(t) for t in range(1, 20)] + [_event(20, 0, total_tokens=0, request_status="failed")]
    points = [_point(0, 0), _point(30, 20)]
    m = _measure(points, events)
    assert (m["events"], m["unmetered"], m["cost_clean"]) == (20, 1, 19_000)
    assert json.loads(m["parts"])[0]["uncertain"] and changes.observation(m, 0, 30, 7 * DAY) is None
    assert not _measure(points, events[1:])["clean"]


def test_consecutive_small_unexplained_rises_are_external_even_across_idle_polls():
    points = [_point(t, pct) for t, pct in enumerate((0, 10, 10.8, 11.5, 11.5, 12, 13, 20))]
    m = _measure(points, [_event(1), _event(7)])
    assert (m["offsite_pct"], m["pct_clean"], m["cost_clean"]) == (3, 17, 2000)
    assert not m["complete"] and json.loads(m["parts"])[0]["uncertain"]


def test_in_flight_usage_can_arrive_after_the_meter_moves_but_not_prove_a_change():
    points = [_point(0, 0), _point(10, 15, 5, busy=1), _point(20, 15, 5)]
    m = _measure(points, [_event(t) for t in range(11, 16)])
    assert (m["pct_clean"], m["offsite_pct"], m["cost_clean"]) == (15, 0, 5000)
    assert json.loads(m["parts"])[0]["uncertain"] and changes.observation(m, 0, 20, 7 * DAY) is None


def test_actual_request_dates_scope_offers_and_keep_small_days_separate(monkeypatch):
    monkeypatch.setattr(rules, "PEAK", {"claude": (range(1), 2.0)})

    def gain(model, when, *, tier, window):
        assert window == "7d" and model == "m"
        return 2 if tier == "pro" and when < "2026-01-07T00:00:00Z" else 1

    points = [_point(0, 0), _point(DAY + 1, 4), _point(DAY + 50, 9), _point(2 * DAY + 50, 12)]
    events = [_event(DAY - 1, 2000, prompt=272_000), _event(DAY + 10, 2000, prompt=272_000),
              _event(DAY + 20, 1000, tier="max"), _event(2 * DAY + 10, 1000)]
    m = _measure(points, events, gain_at=gain)
    assert (m["cost_total"], m["cost_clean"], m["cost_offer"], m["peak_share"]) == (6000, 7000, 2000, 0.6667)
    parts = json.loads(m["parts"])
    assert [(p["day"], p["pct"], p["cost"], p["offer"], p["long_cost"], p["factor"], p["requests"]) for p in parts] == [
        ("2026-01-05", 4, 1000, 1000, 1000, 2, 1), ("2026-01-06", 5, 4000, 1000, 2000, 0, 2),
        ("2026-01-07", 3, 2000, 0, 0, 1, 1)]
    assert parts[0]["tok"] == [135950, 50, 0, 50] and parts[0]["mix"] == {"m": [1000, 136050]}
    assert not any(p["uncertain"] for p in parts)
