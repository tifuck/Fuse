"""Every successful usage read lands in the quota history once."""

from app import db
from app.plan_usage import catalog
from tests.core.plans._support import account, read

WEEK = {"windows": [{"id": "seven_day", "percent": 10.0, "resets_at": "2030-01-01T00:00:00Z"}], "plan_type": "max"}


def _rows(cred):
    return db.fetchall("SELECT * FROM quota_readings WHERE credential_id=? ORDER BY id", (cred,))


def test_a_read_is_kept_and_an_unchanged_one_is_not(fresh_db):
    catalog.ensure_seed()
    _, cred = account()
    read(cred, WEEK)
    read(cred, WEEK)
    read(cred, {**WEEK, "windows": [{**WEEK["windows"][0], "percent": 12.0}]})
    rows = _rows(cred)
    assert [r["plan"] for r in rows] == ["max", "max"]
    assert '"pct":12.0' in rows[-1]["windows"]
    period = db.fetchone("SELECT * FROM credential_plans WHERE credential_id=?", (cred,))
    plan = db.fetchone("SELECT tier FROM sub_plans WHERE id=?", (period["plan_id"],))
    assert period["detected"] == "max" and plan["tier"] == "max"


def test_seeding_again_updates_seeded_tiers_and_keeps_admin_edits(fresh_db):
    catalog.ensure_seed()
    # As an older release seeded them; then an admin saves one.
    db.execute("UPDATE sub_plans SET aliases='[]', price_micros=1, confirmed=0 WHERE provider='chatgpt'")
    edited = db.fetchone("SELECT id FROM sub_plans WHERE provider='chatgpt' AND tier='pro_200'")["id"]
    catalog.save_plan(plan_id=edited, provider="chatgpt", tier="pro_200", label="Pro 200", alias_list=[], price_micros=1,
                      currency="USD", usd_rate=1.0, published_json={}, confirmed=True)
    catalog.ensure_seed()
    rows = {r["tier"]: r for r in db.fetchall("SELECT * FROM sub_plans WHERE provider='chatgpt'")}
    assert catalog.aliases(rows["pro_100"]) == ["prolite"] and rows["pro_100"]["price_micros"] == 100_000_000
    assert rows["pro_100"]["confirmed"] == 1
    assert catalog.aliases(rows["pro_200"]) == [] and rows["pro_200"]["price_micros"] == 1
    assert len(rows) == 4


def test_a_failed_read_or_a_metadata_write_records_nothing(fresh_db):
    _, cred = account()
    row = db.fetchone("SELECT * FROM credentials WHERE id=?", (cred,))
    from app import accounts

    extra = accounts.cred_extra(row)
    extra["billing"] = {**WEEK, "fetched_at": "", "last_error": "http 500"}
    accounts.update_extra(cred, extra)
    accounts.update_extra(cred, {**extra, "email": "a@b.invalid"})
    assert _rows(cred) == []


def test_a_finer_plan_name_continues_the_period_and_a_new_one_starts_another(fresh_db):
    catalog.ensure_seed()
    _, cred = account()
    read(cred, WEEK)
    read(cred, {**WEEK, "rate_limit_tier": "default_claude_max_20x"})
    periods = db.fetchall("SELECT * FROM credential_plans WHERE credential_id=? ORDER BY id", (cred,))
    assert [(p["detected"], p["ended_at"] is None) for p in periods] == [("max_20x", True)]
    read(cred, {**WEEK, "plan_type": "pro"})
    periods = db.fetchall("SELECT * FROM credential_plans WHERE credential_id=? ORDER BY id", (cred,))
    assert [(p["detected"], p["ended_at"] is None) for p in periods] == [("max_20x", False), ("pro", True)]


def test_an_open_period_maps_to_a_plan_once_the_catalog_knows_its_name(fresh_db):
    catalog.ensure_seed()
    _, cred = account()
    max_5x = {**WEEK, "rate_limit_tier": "default_claude_max_5x"}
    db.execute("UPDATE sub_plans SET aliases='[]' WHERE provider='claude' AND tier='max'")
    read(cred, max_5x)
    assert db.fetchone("SELECT plan_id FROM credential_plans WHERE credential_id=?", (cred,))["plan_id"] is None
    catalog.ensure_seed()
    read(cred, {**max_5x, "windows": [{**WEEK["windows"][0], "percent": 12.0}]})
    period = db.fetchone("SELECT * FROM credential_plans WHERE credential_id=?", (cred,))
    plan = db.fetchone("SELECT tier FROM sub_plans WHERE id=?", (period["plan_id"],))
    assert period["detected"] == "max_5x" and plan["tier"] == "max"


def test_grok_tier_display_names_match_seeded_catalog(fresh_db):
    catalog.ensure_seed()
    _, cred = account("grok")
    read(cred, {"credit_usage_percent": 20.0, "period_type": "WEEK", "tier": "SuperGrok Plus"})
    period = db.fetchone("SELECT * FROM credential_plans WHERE credential_id=?", (cred,))
    plan = db.fetchone("SELECT tier, price_micros FROM sub_plans WHERE id=?", (period["plan_id"],))
    assert period["detected"] == "supergrok plus" and plan["tier"] == "super" and plan["price_micros"] == 100_000_000


def test_a_name_that_only_starts_like_the_old_plan_is_an_upgrade(fresh_db):
    catalog.ensure_seed()
    _, cred = account("chatgpt")
    read(cred, WEEK | {"plan_type": "pro"})
    read(cred, WEEK | {"plan_type": "promax"})
    periods = db.fetchall("SELECT p.detected, p.ended_at, s.tier FROM credential_plans p JOIN sub_plans s ON s.id=p.plan_id "
                          "WHERE p.credential_id=? ORDER BY p.id", (cred,))
    assert [(p["detected"], p["tier"], p["ended_at"] is None) for p in periods] == [
        ("pro", "pro_200", False), ("promax", "pro_500", True)]


def test_antigravity_plans_are_named_by_tier_id_and_the_old_name_keeps_its_period(fresh_db):
    catalog.ensure_seed()
    _, cred = account("antigravity")
    gemini = {"windows": [{"id": "gemini-weekly", "group": "Gemini", "window": "weekly", "percent": 10.0,
                           "resets_at": "2030-01-01T00:00:00Z"}]}
    read(cred, gemini | {"plan_type": "Google AI Pro"})
    read(cred, gemini | {"plan_type": "Google AI Pro", "tier_id": "g1-pro-tier", "windows": [{**gemini["windows"][0], "percent": 11.0}]})
    read(cred, gemini | {"plan_type": "Google AI Ultra", "tier_id": "g1-ultra-lite-tier"})
    periods = db.fetchall("SELECT p.detected, p.ended_at, s.tier FROM credential_plans p JOIN sub_plans s ON s.id=p.plan_id "
                          "WHERE p.credential_id=? ORDER BY p.id", (cred,))
    assert [(p["detected"], p["tier"], p["ended_at"] is None) for p in periods] == [
        ("g1-pro-tier", "pro", False), ("g1-ultra-lite-tier", "ultra_5x", True)]
