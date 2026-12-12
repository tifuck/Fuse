"""Subscriptions whose usage is read with an API key (OpenCode Go, Ollama
Cloud) are walked in the background and map to catalog tiers."""
import asyncio
from unittest.mock import AsyncMock, patch

from app import accounts, db
from app.plan_usage import catalog
from app.sources import keyed, usage_walk
from tests.core.usage._support import user


def test_ollama_balance_reads_the_monthly_credits_and_names_the_plan():
    parsed = keyed.parse_usage({"included": {"balance_usd": 75, "allowance_usd": 300,
                                             "period": {"from": "2026-12-01T00:00:00Z", "until": "2027-01-01T00:00:00Z"}},
                                "purchased": {"balance_usd": 5}})
    assert parsed == {"plan_type": "max", "windows": [{"label": "Monthly", "percent": 75.0, "resets_at": "2027-01-01T00:00:00Z"}]}
    legacy = keyed.parse_usage({"included": {"session": {"remaining_percent": 75, "resets_at": "x"},
                                             "weekly": {"remaining_percent": 40}}, "purchased": {"balance_usd": 0}})
    assert [(w["label"], w["percent"]) for w in legacy["windows"]] == [("5-hour", 25.0), ("Weekly", 60.0)]


def test_reported_names_match_their_tiers(fresh_db):
    catalog.ensure_seed()
    with db.tx() as conn:
        tiers = {p: conn.execute("SELECT tier FROM sub_plans WHERE id=?", (catalog.match(conn, p, n),)).fetchone()["tier"]
                 for p, n in (("ollama", "max"), ("nanogpt", "subscription"))}
    assert tiers == {"ollama": "max", "nanogpt": "pro"}


def test_the_walk_reads_an_opencode_go_key(fresh_db):
    cred = accounts.add_credential(keyed.ensure_source("opencode_go"), "go", "sk-go", extra={}, donated_by=user())
    with patch.object(usage_walk.keyed_mod, "refresh_usage", new=AsyncMock(return_value={})) as refresh:
        assert asyncio.run(usage_walk.walk_next()) == f"opencode_go:{cred}"
    assert refresh.await_args.args[0].id == "opencode_go" and refresh.await_args.kwargs == {"force": True}
