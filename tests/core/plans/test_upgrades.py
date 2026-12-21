"""Same credential, two tiers: capture through to Compare and History."""

import asyncio
from unittest.mock import AsyncMock, patch

import pytest

from app import accounts, db
from app.plan_usage import catalog, cycles
from app.sources import chatgpt, devin, devin_proto, kimi, usage_walk
from tests.core.auth._support import sign_in, web_client
from tests.core.plans._support import account, at, epoch, event, read


@pytest.mark.parametrize("provider, old, new, before, after", [
    ("chatgpt", "plus", "pro_100", {"plan_type": "plus"}, {"plan_type": "prolite"}),
    ("zai", "lite", "pro", {"plan_type": "lite"}, {"plan_type": "pro"}),
    ("grok", "supergrok", "super", {"tier": "SuperGrok"}, {"tier": "SuperGrok Plus"}),
    ("claude", "pro", "max", {"plan_type": "pro"}, {"plan_type": "max", "rate_limit_tier": "default_claude_max_5x"}),
    ("cursor", "pro", "pro_plus", {"plan_type": "pro"}, {"plan_type": "pro+"}),
    ("kimi", "plus", "max", {"plan_type": "plus"}, {"plan_type": "max"}),
    ("antigravity", "ultra_5x", "ultra_20x", {"tier_id": "g1-ultra-lite-tier"}, {"tier_id": "g1-ultra-tier"}),
    ("devin", "pro", "max", {"plan_type": "pro"}, {"plan_type": "max"}),
    ("ollama", "pro", "max", {"plan_type": "pro"}, {"plan_type": "max"}),
    ("lyber", "starter", "pro", {"plan_type": "starter"}, {"plan_type": "pro"}),
    ("opencode_go", "go", "go_plus", {}, {}),
    ("mimo", "lite", "pro", {"plan_type": "token plan"}, {"plan_type": "token plan"}),
    ("nanogpt", "pro", "custom", {"plan_type": "subscription"}, {"plan_type": "subscription"}),
])
def test_upgrade_preserves_measured_tiers(fresh_db, monkeypatch, provider, old, new, before, after):
    catalog.ensure_seed()
    if provider == "nanogpt":  # One built-in tier; an admin can add another.
        catalog.save_plan(plan_id=None, provider=provider, tier=new, label="Custom", alias_list=[],
                          price_micros=30_000_000, currency="USD", usd_rate=1, published_json={}, confirmed=True)
    ids = {p["tier"]: p["id"] for p in catalog.plans() if p["provider"] == provider}
    uid, cred = account(provider)
    keyed = provider in ("ollama", "lyber", "opencode_go")

    def observe(minute, plan, pct):
        monkeypatch.setattr(db, "now", lambda: at(minute))
        if provider == "chatgpt":
            week = {"limit_window_seconds": 604800, "used_percent": pct, "reset_at": epoch(1440)}
            usage = chatgpt.parse_usage_payload({**plan, "rate_limit": {"secondary_window": week}})
        else:
            usage = {**plan, "windows": [{"label": "Weekly", "percent": pct, "resets_at": at(1440)}]}
        usage["checked_at" if keyed else "fetched_at"] = at(minute)
        accounts.update_extra(cred, {"plan_usage" if keyed else "billing": usage})

    # Both tiers share one weekly reset, but only the new tier is in the last seven days.
    first = -4 * 1440 - 720
    observe(first, before, 0)
    event(uid, cred, first + 10, 1_000_000)
    observe(first + 20, before, 20)
    cycles.build(cred)
    if before == after:
        catalog.set_account(cred, plan_id=ids[new], price_micros=None, period_months=1, fuse_only=False, changed_at=at(30))
    observe(30, after, 5)
    event(uid, cred, 40, 2_000_000)
    observe(50, after, 15)
    cycles.build(cred, full=True)

    with web_client() as client:
        sign_in(client, uid)
        page = client.get("/plans.json?days=7").json()
        history = client.get("/plans/history.json").json()["tiers"]
    assert page["accounts"][0]["plan"]["plan_id"] == ids[new]
    assert page["accounts"][0]["windows"][0]["capacity"]["usd"] == 20
    assert {t["tier"]: t["measured_through"] for t in page["tiers"]} == {old: at(first + 20), new: None}
    tiers = {t["tier"]: t["by_window"]["7d"] for t in page["tiers"]}
    assert {k: (w["usd"], w["tokens"]["input"]) for k, w in tiers.items()} == {old: (5, 5000), new: (20, 10000)}
    assert history[str(ids[old])][0]["accounts"][0]["end"] == at(30)
    assert history[str(ids[new])][0]["accounts"][0]["start"] == at(30)


def _periods(cred):
    return [p["detected"] for p in db.fetchall(
        "SELECT detected FROM credential_plans WHERE credential_id=? ORDER BY id", (cred,))]


def test_chatgpt_go_is_monitored_for_upgrades(fresh_db):
    _, cred = account("chatgpt")
    read(cred, {"plan_type": "go"})
    assert [(kind, row["id"]) for kind, row in usage_walk.usage_targets()] == [("chatgpt", cred)]


def test_kimi_unnamed_read_does_not_undo_an_upgrade(fresh_db):
    _, cred = account("kimi")
    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred,))
    with patch.object(kimi, "fetch_userinfo", new=AsyncMock(side_effect=[{"plan_type": "Plus"}, None, None])):
        for plan in ("Plus", "Max", ""):
            asyncio.run(kimi.refresh_quota(row, force=True, parsed={"plan_type": plan}))
    assert _periods(cred) == ["plus", "max"]


def test_devin_pro_flag_does_not_overwrite_an_explicit_max_tier(fresh_db):
    _, cred = account("devin")
    read(cred, {"plan_type": "Max"})
    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred,))
    reply = devin_proto.ProtoEncoder()
    reply.message(1, lambda sub: sub.bool(1, True))
    with patch.object(devin, "get_user_jwt", new=AsyncMock(return_value=({"ok": True}, ""))), \
            patch.object(devin, "_unary", new=AsyncMock(return_value=(200, reply.finish()))):
        asyncio.run(devin.refresh_status(row, force=True))
    assert _periods(cred) == ["max"]


def test_mimo_generic_token_plan_does_not_downgrade_a_known_tier(fresh_db):
    catalog.ensure_seed()
    _, cred = account("mimo")
    for plan in ("lite", "pro", "token plan"):
        read(cred, {"plan_type": plan})
    assert _periods(cred) == ["lite", "pro"]
