"""Unconfirmed holiday eligibility is not evidence of a standard-rate charge."""

from datetime import datetime

from app import db
from app.plan_usage import cycles, rules
from tests.core.plans._support import account

HOLIDAY = next(o for o in rules.OFFERS if o.provider == "claude")
CUTOFF = "2026-12-21T18:00:00Z"


def _rate(at, tier="pro", window="7d", when=HOLIDAY.starts_at, model="claude-opus"):
    return at(model, when, tier=tier, window=window), at.uncertain(model, when, tier=tier, window=window)


def _read(cred, plan, when):
    db.execute("INSERT INTO quota_readings(credential_id, provider, taken_at, plan) VALUES (?, 'claude', ?, ?)",
               (cred, when, plan))


def test_only_potential_holiday_charges_are_uncertain():
    at = rules.gain([HOLIDAY], "claude")
    assert _rate(at, when="2026-12-21T18:59:59Z") == (1, False)
    assert _rate(at) == (1, True)
    assert _rate(at, when="2027-01-03T23:59:59Z", tier=None) == (1, True)
    assert _rate(at, when=HOLIDAY.ends_at) == (1, False)
    assert _rate(at, tier="enterprise", window="5h") == (1, True)
    assert _rate(at, tier="free") == (1, False)
    assert _rate(at, window="30d") == (1, False)
    assert _rate(at, model="claude-fable-5-2") == (1, False)
    assert _rate(at, tier="max", model="claude-fable-5-2", window="m:seven_day_fable") == (1, True)
    assert _rate(rules.gain([HOLIDAY._replace(enabled=False)], "claude")) == (1, False)
    assert _rate(rules.gain([HOLIDAY], "chatgpt")) == (1, False)


def test_overrides_do_not_create_proof_or_affect_other_accounts(fresh_db, monkeypatch):
    monkeypatch.setattr(rules, "OFFERS", (HOLIDAY,))
    _, cred = account()
    _, other = account()
    _read(cred, "pro", CUTOFF)

    def rate(cid):
        return _rate(rules.gain(rules.offers(), "claude", credential_id=cid))

    assert rate(cred) == (1, True)
    try:
        rules.set_builtin(HOLIDAY.builtin, "off", cred)
        rules.set_builtin(HOLIDAY.builtin, "on", other)
        assert rate(cred) == (1, False)
        assert rate(other) == (2, False)
    finally:
        for cid in (cred, other):
            rules.set_builtin(HOLIDAY.builtin, "auto", cid)
    assert rate(cred) == rate(other) == (1, True)


def test_build_keeps_only_matching_pre_cutoff_evidence_after_pruning(fresh_db, monkeypatch):
    monkeypatch.setattr(rules, "OFFERS", (HOLIDAY,))
    now = datetime.fromisoformat(HOLIDAY.starts_at.replace("Z", "+00:00")).timestamp()
    monkeypatch.setattr(cycles.time, "time", lambda: now)
    _, personal = account()
    _, team = account()
    _read(personal, "free", "2026-12-21T17:59:59Z")
    _read(team, "pro", "2026-12-21T16:00:00Z")
    cycles.build(team, full=True)
    _read(team, "team", "2026-12-21T17:59:59Z")
    for cred in (personal, team):
        _read(cred, "pro", HOLIDAY.starts_at)
        cycles.build(cred, full=True)
        db.execute("DELETE FROM quota_readings WHERE credential_id=? AND taken_at<?", (cred, CUTOFF))
    individual = rules.gain(rules.offers(), "claude", credential_id=personal)
    organization = rules.gain(rules.offers(), "claude", credential_id=team)
    assert _rate(individual, tier="max") == (2, False)
    assert _rate(individual, tier="team") == (1, True)
    assert _rate(organization, tier="team_premium") == (2, False)
    assert _rate(organization, tier="pro") == (1, True)
    assert _rate(organization, tier="enterprise") == (1, True)


def test_overflowing_offer_stack_is_not_a_measurable_rate():
    offer = rules.Offer("grok", HOLIDAY.starts_at, HOLIDAY.ends_at, 100, "Stack", stack=True)
    at = rules.gain([offer] * 155, "grok")
    assert _rate(at) == (1, True)
