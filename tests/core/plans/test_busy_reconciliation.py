"""A quiet confirmation can settle quota weight, not change evidence."""

import json

import pytest

from app.plan_usage import changes
from .test_metering_accuracy import DAY, _event, _measure, _point


def _part(measured):
    (part,) = json.loads(measured["parts"])
    return part


def test_confirmed_burst_settles_only_its_own_quota_without_repricing():
    points = [_point(0, 0), _point(10, 3, 1), _point(20, 10, 2, busy=1),
              _point(30, 18, 6, busy=1), _point(40, 25, 6)]
    events = [_event(5, usage_status="unknown")] + [_event(t, gain=2) for t in (15, 22, 25, 32, 35)]
    before = _measure(points, events)
    after = _measure([*points, _point(50, 25, 6)], events)
    assert _part(before)["uncertain_pct"] == 25
    assert _part(after) == {**_part(before), "uncertain_pct": 3}
    assert (after["cost_clean"], after["cost_offer"], after["tok_out"]) == (3500, 2500, 350)
    assert not after["complete"] and changes.observation(after, 0, 50, 7 * DAY) is None


def test_meter_ahead_of_completions_needs_a_quiet_confirmation():
    points = [_point(0, 0), _point(10, 15, 5, busy=1), _point(20, 15, 5), _point(30, 15, 5)]
    events = [_event(t) for t in range(11, 16)]
    assert _part(_measure(points[:-1], events))["uncertain_pct"] == 15
    assert _part(_measure(points, [*events, _event(25)]))["uncertain_pct"] == 15
    settled = _measure(points, events)
    assert not _part(settled)["uncertain"] and not settled["complete"]
    assert changes.observation(settled, 0, 30, 7 * DAY) is None


@pytest.mark.parametrize("start,busy,end", [(None, 1, 2), (0, None, 2), (0, 3, 2), (0, 1, 3), (0, 0, 0)])
def test_unavailable_reset_or_mismatched_counters_never_settle(start, busy, end):
    points = [_point(0, 0, start), _point(10, 10, busy, busy=1), _point(20, 20, end), _point(30, 20, end)]
    assert _part(_measure(points, [_event(5), _event(15)]))["uncertain_pct"] == 20


@pytest.mark.parametrize("bad", [{"count_request": 0}, {"usage_status": "unknown"}, {"pricing_known": 0},
                                 {"usage_status": "partial"}, {"outside": True}])
def test_one_bad_stretch_keeps_the_rest_of_the_burst_uncertain(bad):
    points = [_point(0, 0), _point(10, 10, 1, busy=1), _point(20, 20, 2), _point(30, 20, 2)]
    part = _part(_measure(points, [_event(5), _event(15, **bad)]))
    assert part["uncertain_pct"] == part["pct"] >= 10
    assert not part["accounted_missing"]


@pytest.mark.parametrize("end,event", [(20, 20), (DAY + 20, DAY + 15)])
def test_completion_on_the_idle_boundary_or_across_midnight_stays_uncertain(end, event):
    points = [_point(0, 0), _point(10, 10, 1, busy=1), _point(end, 20, 2), _point(end + 10, 20, 2)]
    assert sum(p["uncertain_pct"] for p in json.loads(_measure(points, [_event(5), _event(event)])["parts"])) == 20


def test_a_flat_idle_return_can_confirm_quota_unless_a_sibling_window_was_full():
    points = [_point(0, 0), _point(10, 10, 1, busy=1), _point(20, 10, 1), _point(30, 10, 1)]
    events = [_event(5)]
    assert _part(_measure(points, events))["uncertain_pct"] == 0
    blocked = [(points[0].t, points[1].t)]
    assert _part(_measure(points, events, blocked=blocked))["uncertain_pct"] == 10


def test_missing_counts_follow_only_retained_quota_including_flat_carry():
    points = [_point(0, 0), _point(30, 0), _point(40, 10), _point(50, 15), _point(60, 30), _point(90, 30)]
    events = [_event(t) for t in range(1, 20)] + [_event(20, 0, total_tokens=0), _event(35),
              _event(45, usage_status="partial"), _event(55)]
    events.extend(_event(t) for t in range(61, 80))
    events.append(_event(80, 0, total_tokens=0))
    measured = _measure(points, events)
    part = _part(measured)
    assert (measured["unmetered"], part["accounted_missing"]) == (3, 1)
    assert (part["pct"], part["uncertain_pct"], part["requests"]) == (25, 10, 21)
