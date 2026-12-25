"""Usage analytics (/usage.json and the source cards) on explicit timestamps.

The analytics clock is pinned (stats.datetime) so every bucket boundary is
computed by hand: NOW is Wednesday 2026-11-11 12:30:00 UTC.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from app import accounts, db, stats
from tests.core.usage._support import api_key, source, user

NOW = datetime(2026, 11, 11, 12, 30, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(stats, "datetime", Clock)


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _ago(**delta):
    return _iso(NOW - timedelta(**delta))


def _event(uid, at, model="glm-5.3", provider="zai", key=None, status="success", prompt=1000, cached=600,
           output=200, count=True, **extra):
    db.record_usage(uid, None, None, model,
                    {"prompt_tokens": prompt, "cached_tokens": cached, "completion_tokens": output,
                     "usage_status": "complete", **extra},
                    at, key_id=key, provider=provider, request_status=status, count_request=count)


def _priced_zai():
    db.save_model_price("zai", "glm-5.3", 1_000_000, 100_000, 2_000_000, None)


def test_series_buckets_hold_each_event_once_at_its_own_hour(fresh_db):
    uid = user()
    for at in ("2026-11-10T13:00:00Z", "2026-11-11T10:30:00Z", "2026-11-11T11:00:00Z", "2026-11-11T11:59:59Z",
               "2026-11-10T12:00:00Z"):  # the last is before the window: previous period only
        _event(uid, at)

    data = stats.usage_analytics(uid, range_id="24h")

    series = data["series"]
    assert (len(series), series[0]["at"], series[-1]["at"]) == (25, "2026-11-10T12:00:00Z", "2026-11-11T12:00:00Z")
    # 10:30 is half-way into its hour and stays there (truncated, not rounded up).
    assert {p["at"]: p["requests"] for p in series if p["requests"]} == {
        "2026-11-10T13:00:00Z": 1, "2026-11-11T10:00:00Z": 1, "2026-11-11T11:00:00Z": 2}
    assert sum(p["tokens"] for p in series) == data["summary"]["tokens"] == 4 * 1200
    assert (data["summary"]["requests"], data["previous"]["requests"]) == (4, 1)
    assert data["summary"]["token_change"] == 300.0
    assert data["range"]["from"] == "2026-11-10T12:30:01Z"


def test_openrouter_catalog_is_not_the_serving_endpoints_rate(fresh_db):
    uid = user()
    model = "deepseek/deepseek-v4.1-flash-1214"
    db.save_model_price("openrouter", model, 34_000, 16_500, 600_000, None, origin="auto")
    _event(uid, _ago(hours=1), model, "openrouter", prompt=516046, cached=512000, output=5632, cost_micros=4052)
    summary = stats.usage_analytics(uid, range_id="24h")["summary"]
    assert (summary["cache_saved"], summary["cache_saved_known"], summary["cached"]) == (0, False, 512000)
    assert summary["estimated_cost"] == summary["cost"] == 4052

    db.save_model_price("openrouter", model, 32_000, 8900, 350_000, None, origin="openrouter")
    summary = stats.usage_analytics(uid, range_id="24h")["summary"]
    assert not summary["cache_saved_known"] and summary["estimated_cost"] == 4052
    _priced_zai()
    _event(uid, _ago(hours=2))
    assert stats.usage_analytics(uid, range_id="24h")["summary"]["cache_saved"] == 540
    db.save_model_price("openrouter", model, 90_000, 3000, 382_000, None)
    routed = stats.usage_analytics(uid, range_id="24h", provider="openrouter")
    assert routed["summary"]["cache_saved"] == 44544


def test_go_cache_savings_follow_utc_peak_hours_including_lifetime(fresh_db):
    from app import pricing

    uid = user()
    for hour in (3, 4):
        _event(uid, f"2026-11-11T{hour:02}:00:00Z", "deepseek-v4.1-flash", "opencode_go",
               prompt=100000, cached=100000, output=0, billing_lane="subscription")
    pricing.auto_price(since_days=None)
    for window in ("24h", "all"):
        summary = stats.usage_analytics(uid, range_id=window)["summary"]
        assert summary["cache_saved"] == 44_100
        assert (summary["cached"], summary["cost"]) == (200000, 900)


def test_summary_counts_outcomes_cache_savings_and_sources(fresh_db):
    uid = user()
    key = api_key(uid)
    _priced_zai()
    _event(uid, _ago(hours=1))
    _event(uid, _ago(hours=2), key=key, status="failed")
    _event(uid, _ago(hours=3), key=key, status="cancelled")

    data = stats.usage_analytics(uid, range_id="24h")

    s = data["summary"]
    assert (s["requests"], s["ok_requests"], s["failed"], s["cancelled"]) == (3, 1, 1, 1)
    assert (s["success_rate"], s["per_request"]) == (33.3, 1200)
    # Each event: 400 plain at $1 + 600 cached at $0.10 + 200 out at $2.
    assert s["cost"] == 3 * (400 + 60 + 400) and s["pricing_coverage"] == 100
    # 1800 cached tokens saved (1.00 - 0.10) $/M.
    assert (s["cache_saved"], s["cache_saved_known"]) == (1620, True)
    keys = {row["kind"]: row for row in data["keys"]}
    assert (keys["chat"]["requests"], keys["chat"]["name"]) == (1, "Fuse chat & agents")
    assert (keys["key"]["name"], keys["key"]["requests"], keys["key"]["failed"]) == ("Laptop", 2, 1)
    model = data["models"][0]
    assert (model["failed"], model["error_rate"], model["cache_hit"], model["cost_known"]) == (1, 33.3, 60.0, True)
    assert len(model["spark"]) == len(data["series"])
    assert [r["via"] for r in data["recent"]] == ["Fuse chat", "Laptop", "Laptop"]


def test_short_ranges_still_scan_a_week_for_the_heatmap(fresh_db):
    uid = user()
    _event(uid, _ago(days=5))
    _event(uid, _ago(minutes=5))

    short = stats.usage_analytics(uid, range_id="6h")

    assert short["summary"]["requests"] == 1
    assert short["activity_days"] == 7
    assert sum(requests for _, _, requests in short["activity"]) == 2
    assert all(hour % 3600 == 0 for hour, _, _ in short["activity"])


def test_lifetime_spans_every_event_folds_the_heatmap_and_goes_weekly_past_120_days(fresh_db):
    uid = user()
    key = api_key(uid)
    events = [NOW - timedelta(days=90), NOW - timedelta(days=40), NOW - timedelta(hours=1)]
    _event(uid, _iso(events[0]), key=key)
    _event(uid, _iso(events[1]), model="grok-4.5", provider="grok", status="failed")
    _event(uid, _iso(events[2]))

    data = stats.usage_analytics(uid, range_id="all")

    s = data["summary"]
    assert (s["requests"], s["failed"], s["ok_requests"], s["token_change"]) == (3, 1, 2, None)
    assert data["range"]["bucket"] == "daily" and data["range"]["first_at"] == data["range"]["from"]
    assert len(data["series"]) == 91 and sum(p["requests"] for p in data["series"]) == 3
    assert {p["id"]: p["requests"] for p in data["providers"]} == {"zai": 2, "grok": 1}
    assert not any(m["is_new"] for m in data["models"])
    # Past a month, hourly cells fold into one week: each event keeps its
    # weekday and hour.
    cells = [(datetime.fromtimestamp(hour, timezone.utc), requests) for hour, _, requests in data["activity"]]
    assert sorted((c.weekday(), c.hour, n) for c, n in cells) == sorted((e.weekday(), e.hour, 1) for e in events)

    _event(uid, _ago(days=200))
    weekly = stats.usage_analytics(uid, range_id="all")
    assert weekly["range"]["bucket_seconds"] == 7 * 86400
    assert sum(p["requests"] for p in weekly["series"]) == 4
    assert all(datetime.fromisoformat(p["at"].replace("Z", "+00:00")).weekday() == 0 for p in weekly["series"])


def test_lifetime_sums_days_in_sql_and_shows_what_the_hourly_rows_show(fresh_db, monkeypatch):
    admin, other = user("admin@core.test", admin=True), user("other@core.test")
    key = api_key(admin)
    _priced_zai()
    # Two hours of one day under one key, another provider, a failed request,
    # another account, and the current (partial) hour read from the events.
    _event(admin, _ago(days=2, hours=3), key=key, prompt=1100)
    _event(admin, _ago(days=2, hours=1), key=key, prompt=1300)
    _event(admin, _ago(days=1), model="grok-4.5", provider="grok", status="failed", prompt=1700)
    _event(other, _ago(hours=5), prompt=1900)
    _event(admin, _ago(minutes=10), prompt=2300)
    end = _iso(NOW + timedelta(seconds=1))
    assert len(stats._lifetime_rows(admin, end, "", True)) < len(stats._window_rows(admin, "", end, "", True))
    real_rows, real_heat = stats._lifetime_rows, stats._lifetime_heat

    def hourly(user_id, end, provider, all_users, *, subject_id=None, **_):
        return stats._window_rows(user_id, "", end, provider, all_users, subject_id=subject_id)

    def both(**kwargs):
        monkeypatch.setattr(stats, "_lifetime_rows", real_rows)
        monkeypatch.setattr(stats, "_lifetime_heat", real_heat)
        summed = stats.usage_analytics(admin, range_id="all", **kwargs)
        monkeypatch.setattr(stats, "_lifetime_rows", hourly)
        monkeypatch.setattr(stats, "_lifetime_heat", hourly)
        return summed, stats.usage_analytics(admin, range_id="all", **kwargs)

    token = stats.display_zone.set(ZoneInfo("America/New_York"))
    try:
        summed, hours = both(all_users=True)
        assert summed == hours and summed["summary"]["requests"] == 5
        # Past a month the heatmap folds into one week, summed in SQL too.
        _event(admin, _ago(days=60), prompt=900)
        for kwargs in ({"all_users": True}, {"include_paid": False}, {"provider": "zai"}):
            summed, hours = both(**kwargs)
            assert summed == hours
    finally:
        stats.display_zone.reset(token)


def test_day_buckets_and_labels_follow_the_viewers_time_zone(fresh_db):
    uid = user()
    # 22:00 on the 10th and 01:00 on the 11th in New York (EST, UTC-5).
    _event(uid, "2026-11-11T03:00:00Z")
    _event(uid, "2026-11-11T06:00:00Z")

    token = stats.display_zone.set(ZoneInfo("America/New_York"))
    try:
        data = stats.usage_analytics(uid, range_id="30d")
        label = stats.format_when("2026-11-11T03:00:00Z")
    finally:
        stats.display_zone.reset(token)

    assert {p["at"]: p["requests"] for p in data["series"] if p["requests"]} == {
        "2026-11-10T05:00:00Z": 1, "2026-11-11T05:00:00Z": 1}
    assert label == "10 Nov 2026 22:00 EST"
    assert stats.format_when("2026-11-11T03:00:00Z") == "11 Nov 2026 03:00 UTC"


def test_day_buckets_start_at_a_half_hour_offset_midnight(fresh_db):
    uid = user()
    # 23:45 on the 10th and 00:15 on the 11th in India (IST, UTC+5:30): one UTC hour.
    _event(uid, "2026-11-10T18:15:00Z")
    _event(uid, "2026-11-10T18:45:00Z")

    token = stats.display_zone.set(ZoneInfo("Asia/Kolkata"))
    try:
        data = stats.usage_analytics(uid, range_id="30d")
    finally:
        stats.display_zone.reset(token)

    assert {p["at"]: p["requests"] for p in data["series"] if p["requests"]} == {
        "2026-11-09T18:30:00Z": 1, "2026-11-10T18:30:00Z": 1}
    assert [row[0] for row in data["activity"] if row[2]] == [
        int(datetime(2026, 11, 10, 18, tzinfo=timezone.utc).timestamp())]


@pytest.mark.parametrize("window", ["6h", "7d", "30d", "all"])
def test_local_activity_splits_a_utc_hour_across_midnight(fresh_db, window):
    uid = user()
    _event(uid, "2026-11-10T18:15:00Z")
    _event(uid, "2026-11-10T18:45:00Z", output=300)
    _event(uid, "2026-11-10T18:50:00Z", model="other")
    token = stats.display_zone.set(ZoneInfo("Asia/Kolkata"))
    try:
        data = stats.usage_analytics(uid, range_id=window)
    finally:
        stats.display_zone.reset(token)
    assert data["local_activity"] == [[1, 23, 1200, 1], [2, 0, 2500, 2]]
    assert sum(r for _, _, r in data["activity"]) == 3


@pytest.mark.parametrize("window", ["30d", "all"])
def test_day_buckets_use_midnight_offset_on_both_sides_of_dst(fresh_db, window):
    uid = user()
    for at in ("2026-11-01T03:59:59Z", "2026-11-01T04:00:00Z", "2026-11-02T04:59:59Z", "2026-11-02T05:00:00Z"):
        _event(uid, at)
    token = stats.display_zone.set(ZoneInfo("America/New_York"))
    try:
        data = stats.usage_analytics(uid, range_id=window)
    finally:
        stats.display_zone.reset(token)
    assert {p["at"]: p["requests"] for p in data["series"] if p["requests"]} == {
        "2026-10-31T04:00:00Z": 1, "2026-11-01T04:00:00Z": 2, "2026-11-02T05:00:00Z": 1}


def test_week_buckets_and_folded_activity_follow_historical_offsets(fresh_db):
    uid = user()
    _event(uid, "2026-03-09T04:00:00Z")
    _event(uid, "2026-03-02T05:00:00Z")
    token = stats.display_zone.set(ZoneInfo("America/New_York"))
    try:
        data = stats.usage_analytics(uid, range_id="all")
    finally:
        stats.display_zone.reset(token)
    assert [p["at"] for p in data["series"] if p["requests"]] == ["2026-03-02T05:00:00Z", "2026-03-09T04:00:00Z"]
    assert data["local_activity"] == [[0, 0, 2400, 2]]


def test_all_users_split_accounts_by_provider_and_keep_rows_of_deleted_users(fresh_db):
    admin = user("admin@core.test", admin=True)
    other = user("other@core.test")
    gone = user("gone@core.test")
    _event(admin, _ago(hours=1), prompt=1000, output=0, cached=0)
    _event(admin, _ago(hours=2), model="grok-4.5", provider="grok", prompt=300, output=0, cached=0)
    _event(other, _ago(hours=1), prompt=500, output=0, cached=0)
    _event(gone, _ago(hours=1), prompt=10, output=0, cached=0)
    db.execute("DELETE FROM users WHERE id=?", (gone,))

    data = stats.usage_analytics(admin, range_id="30d", all_users=True)

    users = {u["email"]: u for u in data["users"]}
    assert [(p["id"], p["tokens"], p["requests"]) for p in users["admin@core.test"]["providers"]] == [
        ("zai", 1000, 1), ("grok", 300, 1)]
    assert [(p["id"], p["tokens"]) for p in users["other@core.test"]["providers"]] == [("zai", 500)]
    assert users[f"user {gone}"]["requests"] == 1
    assert data["summary"]["requests"] == 4
    split = {}
    for point in data["series"]:
        for pid, (tokens, requests, _cost) in point["providers"].items():
            t, r = split.get(pid, (0, 0))
            split[pid] = (t + tokens, r + requests)
    assert split == {"zai": (1510, 3), "grok": (300, 1)}

    mine = stats.usage_analytics(admin, range_id="24h")
    theirs = stats.usage_analytics(admin, range_id="24h", subject_id=other, include_accounts=True)
    assert mine["summary"]["requests"] == 2 and mine["users"] == []
    assert (theirs["summary"]["requests"], theirs["summary"]["tokens"]) == (1, 500)
    assert {"admin@core.test", "other@core.test"} <= {row["email"] for row in theirs["account_options"]}


def test_rates_describe_priced_traffic_only(fresh_db):
    uid = user()
    db.save_model_price("zai", "glm-5.3", 2_000_000, None, 0, None)
    _event(uid, _ago(hours=1), prompt=1000, cached=0, output=0)
    _event(uid, _ago(hours=1), model="qwen3", provider="llama", prompt=9000, cached=0, output=0)
    _event(uid, _ago(hours=1), model="x/y", provider="openrouter", prompt=5000, cached=0, output=0, cost_micros=700)

    data = stats.usage_analytics(uid, range_id="24h")

    s = data["summary"]
    # 2700 micros over the 6000 priced tokens, not all 15,000.
    assert (s["blended"], s["cost_per_request"]) == (0.45, 1350)
    assert s["pricing_coverage"] == 66
    models = {m["provider"]: m for m in data["models"]}
    assert (models["llama"]["cost_known"], models["zai"]["cost_known"], models["openrouter"]["cost_known"]) == (
        False, True, True)


def test_subscription_only_hides_paid_and_free_usage_and_splits_the_cost(fresh_db):
    uid = user()
    db.save_model_price("zai", "glm-5.3", 2_000_000, None, 0, None)
    _event(uid, _ago(hours=1), prompt=1000, cached=0, output=0)
    _event(uid, _ago(hours=1), model="qwen3", provider="llama", prompt=9000, cached=0, output=0)
    _event(uid, _ago(hours=1), model="x/y", provider="openrouter", prompt=5000, cached=0, output=0, cost_micros=700)
    _event(uid, _ago(hours=1), model="deepseek-chat", provider="deepseek", prompt=100, cached=0, output=0,
           cost_micros=300)

    both = stats.usage_analytics(uid, range_id="24h")
    subs = stats.usage_analytics(uid, range_id="24h", include_paid=False)

    assert (both["summary"]["subscription_cost"], both["summary"]["paid_cost"], both["summary"]["cost"]) == (
        2000, 1000, 3000)
    assert (subs["summary"]["paid_cost"], subs["summary"]["cost"], subs["summary"]["requests"]) == (0, 2000, 1)
    assert {p["id"] for p in subs["providers"]} == {"zai"}
    assert {r["provider"] for r in subs["recent"]} == {"zai"}
    assert sum(tokens for _, tokens, _ in subs["activity"]) == 1000
    assert subs["include_paid"] is False


def test_billing_kind_follows_the_provider_and_nanogpt_splits_by_model(monkeypatch):
    from app.providers import registry
    from app.sources import nanogpt

    assert [registry.billing(p) for p in ("zai", "opencode_go", "ollama")] == ["subscription"] * 3
    assert [registry.billing(p) for p in ("openrouter", "deepseek", "refuseless", "explabs")] == ["paid"] * 4
    assert [registry.billing(p) for p in ("llama", "endpoint", "nope")] == ["free"] * 3
    monkeypatch.setattr(nanogpt, "catalog_record", lambda model: {"subscription": model == "in-plan"})
    assert (registry.billing("nanogpt", "in-plan"), registry.billing("nanogpt", "extra")) == ("subscription", "paid")


def test_an_unpriced_uncounted_attempt_makes_the_model_cost_incomplete(fresh_db):
    uid = user()
    _event(uid, _ago(hours=2), model="unpriced", prompt=9000, cached=0, output=0, status="failed", count=False)
    _event(uid, _ago(hours=1), model="unpriced", prompt=1000, cached=0, output=0, cost_micros=2000)

    data = stats.usage_analytics(uid, range_id="24h")

    model = data["models"][0]
    assert (model["tokens"], model["requests"], model["cost"]) == (10_000, 1, 2000)
    assert (model["cost_known"], model["per_million"]) == (False, None)
    assert data["providers"][0]["cost_known"] is False


def test_cost_per_request_includes_retries_across_bucket_boundaries(fresh_db):
    uid = user()
    _event(uid, "2026-11-11T10:59:59Z", status="failed", count=False, cost_micros=2000)
    _event(uid, "2026-11-11T11:00:00Z", cost_micros=3000)
    for window in ("6h", "24h", "all"):
        summary = stats.usage_analytics(uid, range_id=window)["summary"]
        assert (summary["cost"], summary["requests"], summary["cost_per_request"]) == (5000, 1, 5000)


def test_cost_per_request_skips_an_attempt_whose_request_is_unpriced(fresh_db):
    uid = user()
    db.save_model_price("zai", "glm-5.3", 2_000_000, None, 0, None)
    _event(uid, _ago(hours=2), prompt=1000, cached=0, output=0, status="failed", count=False)
    _event(uid, _ago(hours=2), prompt=0, cached=0, output=0, usage_status="unknown")
    _event(uid, _ago(hours=1), prompt=1000, cached=0, output=0)

    s = stats.usage_analytics(uid, range_id="24h")["summary"]

    # 4000 micros were spent, but the 2000 of the attempt belong to the unpriced request.
    assert (s["cost"], s["priced"], s["cost_per_request"]) == (4000, 1, 2000)


def test_cost_per_request_leaves_out_a_request_whose_attempt_has_no_price(fresh_db):
    uid = user()
    db.save_model_price("zai", "glm-5.3", 2_000_000, None, 0, None)
    _event(uid, _ago(hours=2), model="unpriced", prompt=9000, cached=0, output=0, status="failed", count=False)
    _event(uid, _ago(hours=2), model="unpriced", prompt=1000, cached=0, output=0, cost_micros=6000)
    _event(uid, _ago(hours=1), prompt=1000, cached=0, output=0)

    s = stats.usage_analytics(uid, range_id="24h")["summary"]

    # The attempt's cost is unknown, so the full cost of its request is too.
    assert s["cost_per_request"] == 2000


def test_pricing_coverage_never_reads_full_while_a_request_is_unpriced(fresh_db):
    uid = user()
    with db.tx() as conn:
        conn.execute(
            """INSERT INTO usage_rollup_hourly (user_id, hour, api_key_id, source_type, model, tokens, requests, priced,
                                                priced_tokens, cost, first_at, last_at)
               VALUES (?, ?, 0, 'zai', 'glm-5.3', 2000, 200, 199, 1990, 1990, ?, ?)""",
            (uid, _ago(hours=3)[:13] + ":00:00Z", _ago(hours=3), _ago(hours=3)),
        )

    assert stats.usage_analytics(uid, range_id="24h")["summary"]["pricing_coverage"] == 99


def test_sources_send_their_true_count_past_the_listed_keys(fresh_db):
    uid = user()
    for n in range(11):
        _event(uid, _ago(hours=1), key=api_key(uid, f"key {n}"), prompt=100 + n)

    data = stats.usage_analytics(uid, range_id="24h")

    assert (len(data["keys"]), data["summary"]["keys_used"]) == (10, 11)


def test_a_provider_filter_and_an_empty_range(fresh_db):
    uid = user()
    _event(uid, _ago(hours=1))
    _event(uid, _ago(hours=1), model="grok-4.5", provider="grok")

    grok = stats.usage_analytics(uid, range_id="24h", provider="grok")
    empty = stats.usage_analytics(uid, range_id="30m", provider="kimi")

    assert [m["name"] for m in grok["models"]] == ["grok-4.5"] and grok["summary"]["requests"] == 1
    assert {"grok", "zai"} <= {row["id"] for row in grok["provider_options"]}
    assert empty["summary"]["empty"] and empty["summary"]["success_rate"] is None
    assert (empty["models"], empty["recent"]) == ([], [])


def test_account_totals_partition_tokens_without_double_counting(fresh_db):
    uid = user()
    key = api_key(uid)
    db.record_usage(uid, None, None, "glm-5.3",
                    {"prompt_tokens": 1000, "cached_tokens": 600, "completion_tokens": 300, "reasoning_tokens": 100,
                     "usage_status": "complete"}, key_id=key, provider="zai")
    db.record_usage(uid, None, None, "grok-4.5", {"prompt_tokens": 500, "completion_tokens": 50,
                                                  "usage_status": "complete"}, provider="grok")

    usage = stats.current_usage(uid)

    totals = usage["totals"]
    assert (totals["prompt_tokens"], totals["output_tokens"], totals["requests"]) == (1500, 350, 2)
    mix = {part["name"]: part["tokens"] for part in usage["mix"]}
    assert mix == {"uncached input": 900, "cached read": 600, "visible output": 250, "reasoning": 100}
    assert sum(mix.values()) == totals["prompt_tokens"] + totals["output_tokens"]
    assert {k["id"]: k["total_tokens"] for k in usage["api_keys"]}[key] == 1300


def test_a_source_card_shows_api_equivalent_cost_only_when_it_is_known(fresh_db):
    uid = user()
    sid = source("grok")
    cred = accounts.add_credential(sid, "pool", "secret", donated_by=uid)
    db.save_model_price("grok", "grok-4.5", 2_000_000, None, 6_000_000, None)
    # The provider's reported cost is what the plan billed; the card shows the API equivalent.
    db.record_usage(uid, sid, cred, "grok-4.5", {"prompt_tokens": 1000, "completion_tokens": 100, "cost_micros": 100,
                                                 "usage_status": "complete"}, provider="grok")

    view = stats.fuse_view(db.fetchone("SELECT * FROM credentials WHERE id=?", (cred,)))
    assert (view["cost_micros"], view["cost_label"], view["cost_partial"]) == (2600, "$0.0026", False)

    db.record_usage(uid, sid, cred, "grok-unpriced", {"prompt_tokens": 10, "usage_status": "complete"}, provider="grok")
    view = stats.fuse_view(db.fetchone("SELECT * FROM credentials WHERE id=?", (cred,)))
    assert view["cost_partial"] and not view["cost_unavailable"]

    db.delete_model_price("grok", "grok-4.5")
    view = stats.fuse_view(db.fetchone("SELECT * FROM credentials WHERE id=?", (cred,)))
    assert (view["cost_label"], view["cost_unavailable"]) == ("", True)


def test_a_source_card_counts_cache_writes_apart_from_uncached_input(fresh_db):
    uid = user()
    sid = source("grok")
    cred = accounts.add_credential(sid, "pool", "secret", donated_by=uid)
    db.record_usage(uid, sid, cred, "grok-4.5", {"prompt_tokens": 1000, "cached_tokens": 600,
                                                  "cache_write_tokens": 300, "usage_status": "complete"},
                    provider="grok")

    view = stats.fuse_view(db.fetchone("SELECT * FROM credentials WHERE id=?", (cred,)))
    assert (view["uncached_tokens"], view["cached_tokens"]) == (100, 600)


def test_provider_options_follow_the_selected_account(fresh_db):
    ada, bob = user("ada@core.test"), user("bob@core.test")
    _event(ada, _ago(hours=1), provider="zai")
    _event(bob, _ago(hours=1), provider="openrouter")
    assert [p["id"] for p in stats.usage_analytics(ada)["provider_options"]] == ["zai"]
    assert [p["id"] for p in stats.usage_analytics(ada, subject_id=bob)["provider_options"]] == ["openrouter"]


def test_zero_token_providers_rank_by_request_count(fresh_db):
    uid = user()
    _event(uid, _ago(hours=1), model="m-a", provider="zai", prompt=0, cached=0, output=0, status="failed")
    for _ in range(3):
        _event(uid, _ago(hours=1), model="m-b", provider="grok", prompt=0, cached=0, output=0, status="failed")
    data = stats.usage_analytics(uid, range_id="24h")
    assert [p["id"] for p in data["providers"]] == ["grok", "zai"]
    assert [m["name"] for m in data["models"]] == ["m-b", "m-a"]
