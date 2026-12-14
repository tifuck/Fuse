"""Quota reads become windows with stable keys, spans and full precision."""

from datetime import datetime, timezone

from app.plan_usage.windows import detected_plan, normalize
from app.sources import chatgpt, claude, zai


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


def test_fable_and_weekly_extra_keep_their_span_even_without_display_labels():
    got = normalize({"windows": [{"id": "seven_day_overage_included", "percent": 10}],
                     "model_windows": [{"id": "seven_day_fable", "percent": 0, "resets_at": "2030-01-02T02:00:00+02:00"}]})
    assert got == [
        {"k": "seven_day_overage_included", "span": 604800, "pct": 10, "reset": None},
        {"k": "m:seven_day_fable", "span": 604800, "pct": 0, "reset": _unix(2030, 1, 2)},
    ]


def test_chatgpt_model_keys_keep_the_span_when_a_long_named_limit_returns_one_meter():
    name = "Codex Spark " + "x" * 28
    five = {"limit_window_seconds": 18000, "used_percent": 12.25}
    week = {"limit_window_seconds": 604800, "used_percent": 15, "reset_at": _unix(2030, 1, 1)}

    def meters(**rate):
        return normalize(chatgpt.parse_usage_payload({
            "rate_limit": {"primary_window": five, "secondary_window": week},
            "additional_rate_limits": [{"limit_name": name, "rate_limit": rate}],
        }))

    both = meters(primary_window=five, secondary_window=week)
    assert [w["k"] for w in both[:2]] == ["5h", "7d"]
    assert both[2]["k"].startswith("m:") and both[3]["k"].startswith("m:") and both[2]["k"] != both[3]["k"]
    assert both[3]["reset"] == _unix(2030, 1, 1) and meters(secondary_window=week) == [*both[:2], both[3]]


def test_chatgpt_missing_usage_is_not_a_zero_percent_plan():
    assert normalize(chatgpt.parse_usage_payload({"plan_type": "plus"})) == []


def test_nonstandard_rate_windows_are_not_rounded_to_the_nearest_tier_window():
    parsed = chatgpt.parse_usage_payload({"rate_limit": {
        "primary_window": {"limit_window_seconds": 5400, "used_percent": 0},
        "secondary_window": {"limit_window_seconds": 14 * 86400, "used_percent": 30},
    }})
    assert [w["k"] for w in normalize(parsed)] == ["90m", "14d"]
    models = [{"name": "Spark 5-hour", "seconds": s, "percent": 5} for s in (5400, 18000)]
    assert [w["k"] for w in normalize({"model_windows": models})] == ["m:spark_90m", "m:spark_5_hour"]


def test_invalid_numbers_do_not_discard_other_meters_or_imply_usage():
    windows = [{"id": "five_hour", "percent": p} for p in (True, "nan", 10 ** 400)]
    windows.append({"id": "seven_day", "percent": 2.25, "resets_at": "1e100"})
    assert normalize({"windows": windows}) == [{"k": "7d", "span": 604800, "pct": 2.25, "reset": None}]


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
    assert detected_plan({"plan_type": "Claude"}) == ""
