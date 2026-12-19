"""Subscriptions whose usage is read with an API key (OpenCode Go, Ollama
Cloud) are walked in the background and map to catalog tiers."""
import asyncio
from unittest.mock import AsyncMock, patch

from app import accounts, db
from app.plan_usage import catalog
from app.sources import chatgpt, keyed, usage_walk
from tests.core.plans._support import account, read
from tests.core.usage._support import user


def test_ollama_balance_reads_the_monthly_credits_and_names_the_plan():
    parsed = keyed.parse_usage({"included": {"balance_usd": 75, "allowance_usd": 300,
                                             "period": {"from": "2026-12-01T00:00:00Z", "until": "2027-01-01T00:00:00Z"}},
                                "purchased": {"balance_usd": 5}})
    assert parsed == {"plan_type": "max", "windows": [{"label": "Monthly", "percent": 75.0,
                                                       "starts_at": "2026-12-01T00:00:00Z", "resets_at": "2027-01-01T00:00:00Z"}]}
    legacy = keyed.parse_usage({"included": {"session": {"remaining_percent": 75, "resets_at": "x"},
                                             "weekly": {"remaining_percent": 40}}, "purchased": {"balance_usd": 0}})
    assert [(w["label"], w["percent"]) for w in legacy["windows"]] == [("5-hour", 25.0), ("Weekly", 60.0)]


def test_reported_names_match_their_tiers(fresh_db):
    catalog.ensure_seed()
    with db.tx() as conn:
        tiers = {p: conn.execute("SELECT tier FROM sub_plans WHERE id=?", (catalog.match(conn, p, n),)).fetchone()["tier"]
                 for p, n in (("ollama", "max"), ("nanogpt", "subscription"))}
    assert tiers == {"ollama": "max", "nanogpt": "pro"}


def test_lyber_reads_its_monthly_credit_and_names_the_plan_by_its_rate_limit(fresh_db):
    from app.sources import lyber

    credits = {"available_micro_usdc": 45_000_000, "spent_micro_usdc": 900_000_000}
    limits = {"month_start": "2026-12-01T00:00:00+00:00", "account": {"monthly_limit_micro": None, "committed_micro": 15_000_000}}
    usage = lyber.parse_usage(credits, limits, {"account": {"requests_per_minute": 500, "concurrent": 32}})
    assert usage == {"plan_type": "max", "windows": [{"label": "Monthly", "percent": 25.0,
                                                      "starts_at": limits["month_start"], "resets_at": "2027-01-01T00:00:00Z"}]}
    assert lyber.parse_usage(credits, limits, None)["plan_type"] == ""  # unread limits: the owner picks the tier
    catalog.ensure_seed()
    _, cred = account("lyber")
    accounts.update_extra(cred, {"plan_usage": {**usage, "checked_at": "2030-01-01T00:00:00Z", "last_error": ""}})
    tier = db.fetchone("SELECT s.tier FROM credential_plans p JOIN sub_plans s ON s.id=p.plan_id WHERE p.credential_id=?", (cred,))
    assert tier["tier"] == "max"


def test_api_key_usage_changed_twice_in_a_second_and_failed_read(fresh_db):
    _, cred = account("opencode_go")
    for pct, error in [(0, ""), (10, ""), (12, "http 500")]:
        usage = keyed.parse_usage({"usage": {"rolling": {"percent": pct}}})
        accounts.update_extra(cred, {"plan_usage": {**usage, "checked_at": "2030-01-01T00:00:00Z", "last_error": error}})
    rows = db.fetchall("SELECT windows FROM quota_readings WHERE credential_id=? ORDER BY id", (cred,))
    assert len(rows) == 2 and '"pct":10.0' in rows[-1]["windows"]


def test_chatgpt_pro_tiers_remain_separate_across_missing_profile_details(fresh_db):
    catalog.ensure_seed()
    _, cred = account("chatgpt")
    for pct, plan in enumerate(["prolite", "", "pro", "promax"]):
        read(cred, chatgpt.parse_usage_payload({"plan_type": plan, "rate_limit": {
            "primary_window": {"limit_window_seconds": 18000, "used_percent": pct}}}))
    rows = db.fetchall("SELECT plan FROM quota_readings WHERE credential_id=? ORDER BY id", (cred,))
    assert [r["plan"] for r in rows] == ["prolite", "prolite", "pro", "promax"]
    tiers = db.fetchall("SELECT s.tier FROM credential_plans p JOIN sub_plans s ON s.id=p.plan_id "
                        "WHERE p.credential_id=? ORDER BY p.id", (cred,))
    assert [r["tier"] for r in tiers] == ["pro_100", "pro_200", "pro_500"]


def test_pro_plus_is_not_just_a_more_precise_name_for_pro(fresh_db):
    catalog.ensure_seed()
    _, cred = account("cursor")
    for plan in ("pro", "pro_plus"):
        read(cred, {"plan_type": plan, "period_type": "MONTH", "credit_usage_percent": 10})
    periods = db.fetchall("SELECT detected FROM credential_plans WHERE credential_id=? ORDER BY id", (cred,))
    assert [p["detected"] for p in periods] == ["pro", "pro_plus"]


def test_catalog_prefers_an_exact_tier_and_leaves_shared_aliases_unassigned(fresh_db):
    catalog.ensure_seed()
    db.execute("UPDATE sub_plans SET aliases=? WHERE provider='chatgpt' AND tier='plus'", ('["pro", "pro_200"]',))
    with db.tx() as conn:
        assert catalog.match(conn, "chatgpt", "pro") is None
        tier_id = catalog.match(conn, "chatgpt", "pro_200")
        assert conn.execute("SELECT tier FROM sub_plans WHERE id=?", (tier_id,)).fetchone()["tier"] == "pro_200"


def test_nonfinite_published_limits_do_not_enter_comparisons():
    assert catalog.published({"published": '{"5h": 1e400, "7d": 10}'}) == {"7d": 10}


def test_the_walk_reads_an_opencode_go_key(fresh_db):
    cred = accounts.add_credential(keyed.ensure_source("opencode_go"), "go", "sk-go", extra={}, donated_by=user())
    with patch.object(usage_walk.keyed_mod, "refresh_usage", new=AsyncMock(return_value={})) as refresh:
        assert asyncio.run(usage_walk.walk_next()) == f"opencode_go:{cred}"
    assert refresh.await_args.args[0].id == "opencode_go" and refresh.await_args.kwargs == {"force": True}
