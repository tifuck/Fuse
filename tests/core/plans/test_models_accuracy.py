"""Model rates and constraints on buying the observed workload."""

import json

import pytest

from app.plan_usage import estimates as e

DAY = 86400
WEEK = 7 * DAY
FABLE = "claude-fable-5-2"
OPUS = "claude-opus-5-5"


def _cycle(pct, dollars, key="7d", span=WEEK, day=1, **extra):
    mix = {m: round(usd * 1e6) for m, usd in dollars.items()}
    cost = sum(mix.values())
    part = {"day": f"2026-12-{day:02}", "pct": pct, "cost": cost, "tok": [cost // 1000, 0, 0, 0],
            "mix": {m: [v, v // 1000] for m, v in mix.items()}, "requests": 10, "long_cost": 0, **extra}
    return {"k": key, "span": span, "rolling": False, "events": 10, "unmetered": 0, "offsite_pct": 0,
            "pct_clean": pct, "cost_clean": cost, "used_clean": None, "model_mix": json.dumps(mix),
            "parts": json.dumps([part]), "tok_in": cost // 1000, "tok_out": 0, "tok_cache_read": 0, "tok_cache_write": 0}


def _caps(rows):
    return {k: e.capacity([r for r in rows if r["k"] == k]) for k in {r["k"] for r in rows}}


def test_small_single_model_samples_still_use_the_ratio_of_sums():
    rows = [_cycle(5, {OPUS: 1}), _cycle(15, {OPUS: 1}, long_cost=500_000)]
    parts = [e._parts(r)[0] for r in rows]
    assert e.model_values(parts[:1])[OPUS]["confidence"] == "low"
    assert e.model_values(parts)[OPUS]["usd"] == e.capacity(rows)["usd"] == 10
    assert e.capacity(rows)["long_share"] == 0.25


def test_strong_evidence_needs_consistency_sampling_and_coverage():
    rows = [_cycle(50, {OPUS: 1}, day=d) for d in range(1, 5)]
    assert e.capacity(rows)["confidence"] == "high"
    assert e.capacity(rows + [_cycle(50, {OPUS: 1.46})])["confidence"] != "high"
    assert e.capacity([_cycle(50, {OPUS: 1}, requests=1)] * 4)["limited"]
    for flag in ({"offsite_pct": 5}, {"unmetered": 1}, {"pct_total": 90}):
        assert e.capacity([{**c, **flag} for c in rows])["limited"]
    assert e.capacity(rows + [_cycle(50, {OPUS: 1}, uncertain=True)])["confidence"] == "low"


def test_almost_duplicate_mixes_do_not_identify_two_rates():
    parts = [e._parts(_cycle(50, {OPUS: 1 + delta, FABLE: 1 - delta}))[0] for delta in (-0.001, 0, 0.001)]
    assert e.model_values(parts) == {}


def test_sparse_mixed_fit_cannot_claim_high_confidence_from_zero_residuals():
    parts = [e._parts(_cycle(80, {OPUS: 8 - 2 * i, FABLE: i}))[0] for i in (1, 2, 3)]
    fits = e.model_values(parts)
    assert {m: v["usd"] for m, v in fits.items()} == {OPUS: 10, FABLE: 5}
    assert fits[OPUS]["confidence"] == fits[FABLE]["confidence"] == "low"


@pytest.mark.parametrize("tier", ["max", "ultra", "team_premium"])
def test_fable_family_shares_half_the_week_by_quota_not_dollars(tier):
    # Both Fables together used 60 of 80 points on only half the API spend.
    rows = [_cycle(30, {FABLE: 3}), _cycle(30, {"claude-fable-5": 3}), _cycle(20, {OPUS: 6})]
    usd, tokens, _ = e.project(rows, _caps(rows), e._spans(rows), "claude", tier)
    assert usd == round(10e6 * e.MONTH / WEEK)
    assert tokens["input"] == round(10000 * e.MONTH / WEEK)


def test_fable_variants_used_together_still_have_a_measurable_family_total():
    rows = [_cycle(60, {FABLE: 3, "claude-fable-5": 3}), _cycle(20, {OPUS: 6})]
    usd, _, _ = e.project(rows, _caps(rows), e._spans(rows), "claude", "max")
    assert usd == round(10e6 * e.MONTH / WEEK)


def test_long_prompt_share_does_not_invent_a_chatgpt_discount():
    rows = [_cycle(50, {"gpt-5.6": 3.5}, long_cost=3_500_000)]
    caps = _caps(rows)
    assert caps["7d"]["long_share"] == 1
    usd, _, _ = e.project(rows, caps, e._spans(rows), "chatgpt", "pro")
    assert usd == 30_440_000


def test_unidentified_weekly_family_share_is_limited():
    rows = [_cycle(50, {OPUS: 2, FABLE: 1}, day=d) for d in range(1, 5)]
    caps = _caps(rows)
    _, _, confidence = e.project(rows, caps, e._spans(rows), "claude", "max")
    assert caps["7d"]["limited"] and confidence == "low"


def test_daily_bottleneck_does_not_lose_half_its_tokens_to_the_weekly_rule():
    rows = [_cycle(50, {FABLE: 50}), _cycle(50, {FABLE: 0.5}, "1d", DAY)]
    (model,) = e._by_model(rows, e._spans(rows), "claude", "max")
    assert model["windows"]["7d"]["usd"] == 100 and model["windows"]["7d"]["usable_usd"] == 50
    assert model["windows"]["1d"]["usable_tokens"] == 1000
    assert (model["possible_usd"], model["possible_tokens"]) == (30.44, 30440)


def test_model_limit_constrains_only_matching_work_and_is_not_halved_again():
    rows = [_cycle(25, {FABLE: 10}), _cycle(25, {OPUS: 10}), _cycle(50, {FABLE: 2.5}, "m:seven_day_fable")]
    spans = e._spans(rows)
    models = {row["model"]: row for row in e._by_model(rows, spans, "claude", "max")}
    assert models[OPUS]["windows"]["7d"]["usable_usd"] == 40
    week = models[FABLE]["windows"]["7d"]
    assert (week["usd"], week["tokens"], week["usable_usd"], week["usable_tokens"]) == (40, 40000, 5, 5000)
    assert models[FABLE]["possible_usd"] == round(5 * e.MONTH / WEEK, 4)
    usd, tokens, _ = e.project(rows, _caps(rows), spans, "claude", "max")
    assert (usd, tokens["input"]) == (round(10e6 * e.MONTH / WEEK), round(10000 * e.MONTH / WEEK))


def test_duplicate_limits_bind_once_and_missing_group_cannot_claim_high_confidence():
    rows = [_cycle(50, {"gemini": usd}, key, day=d) for key, usd in (("gemini:7d", 7), ("gemini:7d:other", 3.5))
            for d in range(1, 5)]
    usd, _, confidence = e.project(rows, _caps(rows), e._spans(rows), "antigravity", "pro")
    assert (usd, confidence) == (30_440_000, "low")
    rows += [_cycle(50, {OPUS: 3.5}, "claude_gpt:7d", day=d) for d in range(1, 5)]
    usd, _, confidence = e.project(rows, _caps(rows), e._spans(rows), "antigravity", "pro")
    assert (usd, confidence) == (60_880_000, "high")
