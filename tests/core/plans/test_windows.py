"""Quota reads become windows with stable keys, spans and full precision."""

from datetime import datetime, timezone

from app.plan_usage.windows import detected_plan, normalize
from app.sources import claude, zai


def _unix(*day):
    return int(datetime(*day, tzinfo=timezone.utc).timestamp())


def test_claude_windows_keep_their_own_keys_and_spans():
    parsed = claude.parse_usage_payload({
        "five_hour": {"utilization": 12.5, "resets_at": "2026-12-09T15:00:00Z"},
        "seven_day": {"utilization": 40.25, "resets_at": "2026-12-12T00:00:00Z"},
        "seven_day_overage_included": {"utilization": 3},
        "seven_day_fable": {"utilization": 50},
    })
    got = {w["k"]: w for w in normalize(parsed)}
    assert set(got) == {"5h", "7d", "seven_day_overage_included", "m:seven_day_fable"}
    assert got["5h"]["span"] == 5 * 3600 and got["5h"]["pct"] == 12.5
    assert got["7d"]["span"] == 7 * 86400 and got["7d"]["reset"] == _unix(2026, 12, 12)


def test_zai_credit_windows_carry_units_used_and_the_limit():
    parsed = zai.parse_quota_payload({"limits": [
        {"type": "CREDIT_LIMIT", "unit": 3, "number": 5, "percentage": 25, "currentValue": 3000, "usage": 12000,
         "nextResetTime": 1_900_000_000_000},
        {"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "percentage": 10, "currentValue": 6000, "usage": 60000},
    ]})
    got = {w["k"]: w for w in normalize(parsed)}
    assert got["5h"]["used"] == 3000 and got["5h"]["cap"] == 12000 and got["5h"]["reset"] == 1_900_000_000
    assert got["7d"]["used"] == 6000 and got["7d"]["cap"] == 60000


def test_antigravity_groups_do_not_collide():
    billing = {"windows": [
        {"id": "a", "label": "Gemini · 5-hour", "group": "Gemini", "window": "5h", "percent": 10, "resets_at": ""},
        {"id": "b", "label": "Claude & GPT · 5-hour", "group": "Claude & GPT", "window": "5h", "percent": 20, "resets_at": ""},
    ]}
    assert [w["k"] for w in normalize(billing)] == ["gemini:5h", "claude_gpt:5h"]


def test_a_plan_without_windows_reads_as_one_plan_window():
    got = normalize({"credit_usage_percent": 33.3, "period_start": "2026-12-01T00:00:00Z", "period_end": "2026-12-31T00:00:00Z"})
    assert got == [{"k": "plan", "span": 30 * 86400, "pct": 33.3, "reset": _unix(2026, 12, 31)}]


def test_plan_window_falls_back_to_period_type_when_bounds_are_missing():
    week = normalize({"credit_usage_percent": 25.0, "period_type": "WEEK", "period_start": "", "period_end": ""})
    month = normalize({"credit_usage_percent": 10.0, "period_type": "MONTH"})
    assert week == [{"k": "plan", "span": 7 * 86400, "pct": 25.0, "reset": None}]
    assert month == [{"k": "plan", "span": 30 * 86400, "pct": 10.0, "reset": None}]


def test_claude_rate_limit_tier_names_max_20x():
    assert detected_plan({"plan_type": "max", "rate_limit_tier": "default_claude_max_20x"}) == "max_20x"
    assert detected_plan({"plan_type": "Pro"}) == "pro"
