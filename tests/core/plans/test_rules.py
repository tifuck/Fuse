"""A plan's value is its standard quota: offers, resets, peak hours, paid
extras and the mix of models must not move it."""

import json

import pytest

from app import db
from app.plan_usage import catalog, cycles, rules, views
from tests.core.auth._support import sign_in, web_client
from tests.core.plans._support import account, at, epoch, event, reading
from tests.core.usage._support import user

DAY = 24 * 60


def _win(pct, reset, k="7d", span=7 * 86400):
    return {"k": k, "span": span, "pct": pct, "reset": epoch(reset) if reset is not None else None}


def _cycles(cred):
    cycles.build(cred, full=True)
    return db.fetchall("SELECT * FROM quota_cycles WHERE credential_id=? ORDER BY k, start_at", (cred,))


def _plan(cred, provider, name):
    catalog.ensure_seed()
    with db.tx() as conn:
        catalog.note_plan(conn, cred, provider, name, at(-30 * DAY))


@pytest.mark.parametrize("models,expected", [("", 4_000_000), ("opus", 4_000_000), ("fable", 6_000_000)])
def test_an_offer_counts_at_the_standard_rate_and_apart_as_a_bonus(fresh_db, monkeypatch, models, expected):
    monkeypatch.setattr(rules, "OFFERS", (rules.Offer("claude", at(60), at(DAY), 2.0, "2x", models),))
    uid, cred = account()
    _plan(cred, "claude", "max")
    reading(cred, 0, [_win(0, 5 * DAY)], plan="max")
    event(uid, cred, 30, 2_000_000, model="claude-opus-5-5")
    reading(cred, 59, [_win(20, 5 * DAY)], plan="max", invokes=1)
    event(uid, cred, 90, 4_000_000, model="claude-opus-5-5")
    reading(cred, 120, [_win(40, 5 * DAY)], plan="max", invokes=2)
    (cycle,) = _cycles(cred)
    assert (cycle["cost_clean"], cycle["cost_total"], cycle["cost_offer"]) == (expected, 6_000_000, 6_000_000 - expected)
    (acct,) = views.page(uid, False)["accounts"]
    assert acct["month"]["offer_usd"] == (6_000_000 - expected) / 1e6
    assert acct["windows"][0]["capacity"]["usd"] == expected / 1e6 * 2.5


def test_overlapping_offers_do_not_multiply(monkeypatch):
    rows = [rules.Offer("claude", "2026-12-21T19:00:00Z", "2027-01-04T00:00:00Z", 2.0, "a"),
            rules.Offer("claude", "2026-12-21T19:00:00Z", "2027-01-04T00:00:00Z", 2.0, "typed in again")]
    gain = rules.gain(rows, "claude")
    assert [gain("m", t) for t in ("2026-12-21T18:59:59Z", "2026-12-21T19:00:00Z", "2027-01-04T00:00:00Z")] == [1, 2, 1]
    assert rules.gain(rows, "chatgpt")("m", "2026-12-25T00:00:00Z") == 1


def test_peak_hours_count_at_the_off_peak_rate(fresh_db, monkeypatch):
    monkeypatch.setattr(rules, "PEAK", {"zai": (range(24), 2.0)})
    monkeypatch.setattr(rules, "is_peak", lambda provider, t: t >= epoch(60))
    uid, cred = account("zai")
    reading(cred, 0, [_win(0, 5 * DAY)])
    event(uid, cred, 30, 4_000_000)
    reading(cred, 59, [_win(20, 5 * DAY)], invokes=1)
    event(uid, cred, 90, 2_000_000)
    reading(cred, 120, [_win(40, 5 * DAY)], invokes=2)
    (cycle,) = _cycles(cred)
    assert (cycle["cost_clean"], cycle["peak_share"]) == (8_000_000, 0.3333)


def test_a_reset_seen_while_the_window_is_idle_is_still_a_reset(fresh_db):
    # ChatGPT, 2026-12-19: 100%, a granted reset, then 0% with a reset time
    # that moves with the clock until the first request.
    uid, cred = account("chatgpt")
    reading(cred, 0, [_win(0, 5 * DAY)])
    event(uid, cred, 30, 9_000_000)
    reading(cred, 60, [_win(90, 5 * DAY)], invokes=1)
    for t in (100, 105, 110):
        reading(cred, t, [_win(0, t + 7 * DAY)], invokes=1)
    event(uid, cred, 112, 1_000_000)
    reading(cred, 115, [_win(10, 111 + 7 * DAY)], invokes=2)
    before, after = _cycles(cred)
    assert (after["start_kind"], after["reset_pct"], after["start_at"]) == ("reset", 90, at(111))
    assert (before["cost_clean"], after["cost_clean"], after["rolling"]) == (9_000_000, 1_000_000, 0)


def test_an_idle_window_without_a_reset_time_is_no_cycle(fresh_db):
    uid, cred = account()
    five = lambda pct, reset: [_win(pct, reset, "5h", 18000)]
    for t in (-120, -60):
        reading(cred, t, five(0, None))
    event(uid, cred, 10, 1_000_000)
    reading(cred, 20, five(10, 300))
    reading(cred, 400, five(0, None), invokes=1)
    (cycle,) = _cycles(cred)
    assert (cycle["start_at"], cycle["closed"], cycle["pct_clean"]) == (at(0), 1, 10)


def test_requests_still_running_at_the_limit_do_not_stretch_the_window(fresh_db):
    # ChatGPT Plus, 2026-12-15: the last read before 100% said 85%.
    uid, cred = account()
    reading(cred, 0, [_win(0, 5 * DAY)])
    event(uid, cred, 30, 8_000_000)
    reading(cred, 60, [_win(80, 5 * DAY)], invokes=1)
    event(uid, cred, 70, 9_000_000)
    reading(cred, 90, [_win(100, 5 * DAY)], invokes=2)
    (cycle,) = _cycles(cred)
    assert (cycle["pct_total"], cycle["pct_clean"], cycle["cost_clean"]) == (100, 80, 8_000_000)


def test_a_new_model_without_a_price_costs_only_its_own_stretch(fresh_db):
    uid, cred = account()
    reading(cred, 0, [_win(0, 5 * DAY)])
    event(uid, cred, 30, 2_000_000)
    reading(cred, 60, [_win(20, 5 * DAY)], invokes=1)
    event(uid, cred, 70, 0, model="claude-opus-5-6", priced=0)
    reading(cred, 90, [_win(35, 5 * DAY)], invokes=2)
    (cycle,) = _cycles(cred)
    assert (cycle["clean"], cycle["pct_total"], cycle["pct_clean"], cycle["cost_clean"]) == (1, 35, 20, 2_000_000)


def test_paid_extras_are_not_the_plans_quota(fresh_db):
    # Fable runs on usage credits on Pro, and so does everything while the
    # five-hour window is full: the week does not move.
    uid, cred = account()
    _plan(cred, "claude", "pro")
    both = lambda five, week: [_win(five, 300, "5h", 18000), _win(week, 5 * DAY)]
    reading(cred, 0, both(0, 0))
    event(uid, cred, 10, 1_000_000, model="claude-opus-5-5")
    event(uid, cred, 11, 7_000_000, model="claude-fable-5-2")
    reading(cred, 20, both(100, 10), invokes=2)
    event(uid, cred, 30, 5_000_000, model="claude-opus-5-5")
    reading(cred, 40, both(100, 10), invokes=3)
    five, week = _cycles(cred)
    assert (five["cost_clean"], week["cost_clean"], week["cost_total"]) == (1_000_000, 1_000_000, 13_000_000)


def test_a_turn_finished_past_a_full_five_hours_still_counts_for_the_week(fresh_db):
    uid, cred = account()
    both = lambda five, week: [_win(five, 300, "5h", 18000), _win(week, 5 * DAY)]
    for t, five, week in ((0, 0, 0), (20, 100, 10), (40, 100, 12)):
        reading(cred, t, both(five, week), invokes=t)
        event(uid, cred, t + 10, 1_000_000 if t < 20 else 200_000)
    _, week = _cycles(cred)
    assert (week["pct_clean"], week["cost_clean"]) == (12, 1_200_000)


def _part(pct, **mix):
    return {"day": "2026-12-12", "pct": pct, "cost": sum(mix.values()), "tok": [0, 0, 0, 0],
            "mix": {m: [c, c] for m, c in mix.items()}}


def test_models_on_one_plan_are_told_apart_even_on_mixed_days():
    # 1% buys 2 of opus and 1 of fable (USD millionths x 10,000).
    usd = lambda parts: {m: v["usd"] for m, v in views.model_values(parts).items()}
    mixed = [_part(20, opus=200_000, fable=100_000), _part(30, opus=100_000, fable=250_000), _part(25, opus=400_000, fable=50_000)]
    assert usd(mixed) == {"opus": 2.0, "fable": 1.0}
    assert usd([_part(10, opus=200_000)]) == {"opus": 2.0}
    # Always used in one proportion, nothing says which one costs more.
    assert usd([_part(20, opus=200_000, fable=100_000), _part(40, opus=400_000, fable=200_000), _part(10, opus=100_000, fable=50_000)]) == {}
    assert usd([]) == {}


def test_a_model_capped_to_part_of_the_week_gets_that_part_of_the_month(fresh_db):
    uid, cred = account()
    _plan(cred, "claude", "max")
    for start, model in ((0, "claude-opus-5-5"), (60, "claude-fable-5-2")):
        reading(cred, start, [_win(start / 3, 5 * DAY)])
        event(uid, cred, start + 5, 2_000_000, model=model)
        reading(cred, start + 50, [_win(start / 3 + 20, 5 * DAY)], invokes=start + 1)
    # The same day holds both models: only the five-hour windows tell them apart.
    (cycle,) = _cycles(cred)
    parts = [_part(20, **{"claude-opus-5-5": 2_000_000}), _part(20, **{"claude-fable-5-2": 2_000_000})]
    db.execute("UPDATE quota_cycles SET parts=? WHERE id=?", (json.dumps(parts), cycle["id"]))
    (tier,) = views.page(uid, False)["tiers"]
    opus, fable = tier["models"]
    assert (opus["model"], opus["windows"]["7d"]["usd"], fable["windows"]["7d"]["usd"]) == ("claude-opus-5-5", 10, 10)
    assert fable["share"] == 0.5 and fable["possible_usd"] == pytest.approx(opus["possible_usd"] / 2, rel=1e-3)
    stranger = views.page(user("stranger@core.test"), False)["tiers"]
    assert stranger[0]["models"] == [] and "fable" not in json.dumps(stranger)


def test_a_week_has_a_point_for_each_day_that_moved_it(fresh_db, monkeypatch):
    from tests.core.plans import _support

    monkeypatch.setattr(_support, "T0", _support.T0.replace(hour=0, minute=0, second=0))
    monkeypatch.setattr(cycles.time, "time", lambda: epoch(3 * DAY))
    uid, cred = account()
    _plan(cred, "claude", "max")
    reading(cred, 0, [_win(0, 5 * DAY)])
    pct = 0
    for day, rise in enumerate((20, 4, 8)):  # 4 points say too little alone: they join the next day
        event(uid, cred, day * DAY + 60, rise * 100_000)
        pct += rise
        reading(cred, day * DAY + 90, [_win(pct, 5 * DAY)], invokes=day + 1)
    cycles.build(cred)
    ((meter,),) = views.history(uid, False)["tiers"].values()
    points = meter["series"][0]["points"]
    assert [(p["day"], p["usd"], p["open"]) for p in points] == [(at(90)[:10], 10, False), (at(2 * DAY)[:10], 10, True)]


def test_only_an_admin_adds_an_offer_and_it_measures_past_cycles_again(fresh_db):
    before = rules.digest(rules.offers())
    form = {"provider": "grok", "label": "Weekend 2x", "models": "", "starts_at": "2026-12-26T00:00", "ends_at": "2026-12-28T00:00", "factor": "2"}
    with web_client() as client:
        sign_in(client, user("plain@core.test"))
        client.post("/admin/plans/offers", data=form, follow_redirects=False)
        assert rules.offers() == []
        boss = user("boss@core.test")
        db.execute("UPDATE users SET is_admin=1 WHERE id=?", (boss,))
        sign_in(client, boss)
        assert client.post("/admin/plans/offers", data={**form, "ends_at": "2026-12-25T00:00"}, follow_redirects=False).status_code == 400
        assert client.post("/admin/plans/offers", data=form, follow_redirects=False).status_code == 303
        (offer,) = rules.offers()
        assert (offer.starts_at, offer.factor) == ("2026-12-26T00:00:00Z", 2) and rules.digest([offer]) != before
        assert "Weekend 2x" in client.get("/admin/pricing").text
        client.post("/admin/plans/offers/delete", data={"offer_id": offer.id}, follow_redirects=False)
    assert rules.offers() == []
