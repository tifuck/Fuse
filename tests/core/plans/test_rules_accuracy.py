"""Published reduced-burn offers apply only to demonstrably eligible usage."""

import pytest

from app import db
from app.plan_usage import catalog, cycles, rules
from tests.core.auth._support import sign_in, web_client
from tests.core.plans._support import account, at, epoch, event, reading

# The area fixture switches the real calendar off during each test.
BUILTINS = rules.OFFERS
START = "2026-12-21T00:00:00Z"
END = "2026-12-28T00:00:00Z"


def test_exact_model_and_explicit_family_do_not_match_neighbors():
    flash = rules.gain(BUILTINS, "zai")
    assert flash("GLM-5.3-Flash", START) == 2
    assert flash("glm-5.3-flashx", START) == flash("other-glm-5.3-flash", START) == 1
    assert flash("glm-5.3-flash", "2026-12-24T16:00:00Z") == 1
    family = rules.Offer("zai", START, END, 2, "Flash", models="family:glm-5.3-flash")
    rate = rules.gain([family], "zai")
    assert rate("glm-5.3-flash-fast", START) == 2 and rate("glm-5.3-flashx", START) == 1
    assert not rules.outside_plan("claude", "pro", "claude-fablex")
    assert rules.model_share("claude", "max", "claude-fablex") == 1


def test_peak_and_complement_follow_utc_including_weekends():
    offer = rules.Offer("zai", START, END, 2, "Peak", weekdays="12345", start_hour=6, end_hour=10)
    rate = rules.gain([offer, offer._replace(offpeak=True, factor=3)], "zai")
    assert [rate("m", f"2026-12-21T{hour}:00:00Z") for hour in ("05", "06", "09", "10")] == [3, 2, 2, 3]
    assert rate("m", "2026-12-26T07:00:00Z") == 3
    assert rate("m", END) == 1
    night = rules.gain([offer._replace(start_hour=23, end_hour=3)], "zai")
    assert night("m", "2026-12-26T02:00:00Z") == 2 and night("m", START) == 1


def test_only_explicit_stack_multiplies_the_best_applicable_rate():
    offer = rules.Offer("grok", START, END, 2, "Sale")
    rows = [offer, offer._replace(factor=3), offer._replace(stack=True, tier="plus", window="7d", credential_id=7)]
    rate = rules.gain(rows, "grok", credential_id=7)
    assert rate("m", START, tier="plus", window="7d") == 6
    assert rate("m", START, tier="plus", window="5h") == 3
    assert rate("m", START, window="7d") == 3
    assert rules.gain(rows, "grok")("m", START, tier="plus", window="7d") == 3


def test_claude_cutoff_requires_provider_evidence_or_confirmation(fresh_db, monkeypatch):
    monkeypatch.setattr(rules, "OFFERS", BUILTINS)
    _, cred = account()
    _, other = account()
    holiday = next(o for o in BUILTINS if o.provider == "claude")
    db.execute("UPDATE credentials SET created_at=? WHERE id=?", (START, cred))

    def rate(cid=cred):
        return rules.gain(rules.offers(), "claude", credential_id=cid)

    def value(cid=cred):
        return rate(cid)("claude-opus", holiday.starts_at, tier="pro", window="7d")

    assert value() == 1
    for minute, expected in (("18:00:00", 1), ("17:59:59", 2)):
        db.execute("INSERT INTO quota_readings(credential_id, provider, taken_at, plan) VALUES (?, 'claude', ?, 'pro')",
                   (cred, f"2026-12-21T{minute}Z"))
        assert value() == expected
    at_time = rate()
    assert at_time("claude-opus", holiday.ends_at, tier="max", window="7d") == 1
    assert at_time("claude-opus", holiday.starts_at, tier="free", window="5h") == 1
    assert at_time("claude-opus", holiday.starts_at, tier="team", window="5h") == 1
    assert at_time("claude-opus", holiday.starts_at, tier="max", window="30d") == 1
    assert at_time("claude-fable-5-2", holiday.starts_at, tier="pro", window="7d") == 1
    assert at_time("claude-fable-5-2", holiday.starts_at, tier="max", window="m:seven_day_fable") == 2
    before = rules.digest(rules.offers())
    try:
        rules.set_builtin(holiday.builtin, "off", cred)
        assert value() == value(other) == 1 and before != rules.digest(rules.offers())
        rules.set_builtin(holiday.builtin, "on", other)
        assert value() == 1 and value(other) == 2
        rules.set_builtin(holiday.builtin, "off")
        assert value(other) == 1
    finally:
        for cid in (cred, other, None):
            rules.set_builtin(holiday.builtin, "auto", cid)
    assert rules.digest(rules.offers()) == before


def test_scoped_edit_is_validated_isolated_and_removed_with_its_offer(fresh_db):
    catalog.ensure_seed()
    uid, cred = account()
    _, wrong = account("zai")
    db.execute("UPDATE users SET is_admin=1 WHERE id=?", (uid,))
    form = dict(provider="claude", label="Reduced burn", factor="2", starts_at=START[:16], ends_at=END[:16],
                credential_id=cred, tier="max", window="5h", weekdays="12345", start_hour="6", end_hour="10")
    with web_client() as client:
        sign_in(client, uid)

        def save(**changes):
            return client.post("/admin/plans/offers", data={**form, **changes}, follow_redirects=False).status_code

        for bad in (dict(credential_id=wrong), dict(tier="lite"), dict(weekdays="8"), dict(start_hour=10),
                    dict(window="*"), dict(models="glm*")):
            assert save(**bad) == 400
        assert save() == 303
        (row,) = rules.offers()
        try:
            before = rules.digest([row])
            assert save(offer_id=row.id, offpeak="1") == 303
            (updated,) = rules.offers()
            assert updated == row._replace(offpeak=True) and rules.digest([updated]) != before
            assert rules.gain([updated], "claude", credential_id=cred)("m", START, tier="max", window="5h") == 2
            assert rules.gain([updated], "claude", credential_id=wrong)("m", START, tier="max", window="5h") == 1
            tier = db.fetchone("SELECT id FROM sub_plans WHERE provider='claude' AND tier='max'")["id"]
            with pytest.raises(ValueError, match="in use"):
                catalog.delete_plan(tier)
        finally:
            rules.remove(row.id)
        assert not db.fetchone("SELECT 1 FROM schema_meta WHERE key=?", (f"plan-offer:v1:{row.id}",))


def test_undated_tier_correction_remeasures_extras_and_preserves_referenced_plans(fresh_db):
    catalog.ensure_seed()
    uid, cred = account()
    with db.tx() as conn:
        catalog.note_plan(conn, cred, "claude", "pro", at(-10))
    for t, pct in ((0, 0), (30, 20)):
        reading(cred, t, [{"k": "7d", "span": 604800, "pct": pct, "reset": epoch(7200)}], invokes=2 if t else 0)
    event(uid, cred, 10, 1_000_000, model="claude-opus-5-5")
    event(uid, cred, 20, 2_000_000, model="claude-fable-5-2")
    cycles.build(cred)
    cost = "SELECT cost_clean FROM quota_cycles WHERE credential_id=?"
    assert db.fetchone(cost, (cred,))["cost_clean"] == 1_000_000
    tier = db.fetchone("SELECT id FROM sub_plans WHERE provider='claude' AND tier='max'")["id"]
    catalog.set_account(cred, plan_id=tier, price_micros=None, period_months=None, fuse_only=False)
    assert db.fetchone(cost, (cred,))["cost_clean"] == 3_000_000
    with pytest.raises(ValueError, match="in use"):
        catalog.delete_plan(tier)
    db.execute("DELETE FROM credential_plans WHERE credential_id=?", (cred,))
    with pytest.raises(ValueError, match="in use"):
        catalog.delete_plan(tier)
