"""Only evidence that can constrain the workload grades a monthly estimate."""

import pytest

from app.plan_usage import estimates as e

from .test_models_accuracy import DAY, FABLE, OPUS, _caps, _cycle


def _week(model=OPUS):
    return [_cycle(50, {model: 3.5}, day=d) for d in range(1, 5)]


@pytest.mark.parametrize("missing,accounted,pct,grade,why", [
    (1, 1, 1, "high", set()),
    (1, 1, 5, "medium", {"uncertain"}),
    (1, 1, 11, "low", {"uncertain"}),
    (2, 1, 1, "low", {"coverage"}),
    (1, 1, 0, "low", {"coverage"}),
])
def test_only_matched_missing_requests_use_the_quota_weight(missing, accounted, pct, grade, why):
    rows = [_cycle(50, {OPUS: 3.5}, day=d, uncertain=True, uncertain_pct=pct, accounted_missing=accounted)
            for d in range(1, 5)]
    for row in rows:
        row["unmetered"] = missing
    caps = _caps(rows)
    spans = e._spans(rows)
    reasons = set()
    assert caps["7d"]["confidence"] == grade
    assert e.project(rows, caps, spans, "claude", "max", reasons=reasons)[2] == grade
    assert reasons == why
    assert e._by_model(rows, spans, "claude", "max")[0]["confidence"] == grade


@pytest.mark.parametrize("daily,usd,grade,why", [
    (5, 30_440_000, "high", set()),
    (0.55, 30_440_000, "low", {"near", "sparse"}),
    (0.5, 30_440_000, "low", {"sparse"}),
    (0.25, 15_220_000, "low", {"sparse"}),
])
def test_sparse_daily_limit_grades_only_a_possible_bottleneck(daily, usd, grade, why):
    rows = _week() + [_cycle(50, {OPUS: daily}, "1d", DAY)]
    caps = _caps(rows)
    spans = e._spans(rows)
    reasons = set()
    value, tokens, confidence = e.project(rows, caps, spans, "claude", "max", reasons=reasons)
    assert (value, tokens["input"], confidence, reasons) == (usd, usd // 1000, grade, why)
    assert caps["1d"]["limited"] and not caps["7d"]["limited"]
    (model,) = e._by_model(rows, spans, "claude", "max")
    assert (model["possible_usd"], model["confidence"]) == (usd / 1e6, grade)


def test_observed_scatter_can_reach_the_bottleneck_even_if_the_mean_is_far_away():
    rows = _week() + [_cycle(50, {OPUS: usd}, "1d", DAY, d) for d, usd in enumerate((0.45, 5, 5, 5), 1)]
    reasons = set()
    value, _, grade = e.project(rows, _caps(rows), e._spans(rows), "claude", "max", reasons=reasons)
    assert (value, grade, reasons) == (30_440_000, "low", {"variable", "near"})


def test_far_limit_must_still_have_some_certain_movement():
    rows = _week() + [_cycle(50, {OPUS: 5}, "1d", DAY, d, uncertain=True, uncertain_pct=50) for d in range(1, 5)]
    reasons = set()
    assert e.project(rows, _caps(rows), e._spans(rows), "claude", "max", reasons=reasons)[2] == "low"
    assert "uncertain" in reasons


def test_compare_applicable_limits_after_the_family_share():
    rows = _week(FABLE) + [_cycle(50, {FABLE: 4}, "m:seven_day_fable"), _cycle(50, {OPUS: 1}, "m:seven_day_opus")]
    reasons = set()
    value, _, grade = e.project(rows, _caps(rows), e._spans(rows), "claude", "max", reasons=reasons)
    assert (value, grade, reasons) == (15_220_000, "high", set())
    (model,) = e._by_model(rows, e._spans(rows), "claude", "max")
    assert (model["possible_usd"], model["confidence"]) == (15.22, "high")


@pytest.mark.parametrize("extra,why", [
    ({"span": None}, "missing"),
    ({"offsite_pct": 1}, "coverage"),
    ({"unmetered": 1}, "coverage"),
])
def test_unknown_evidence_has_no_safe_distance(extra, why):
    rows = _week() + [{**_cycle(50, {OPUS: 50}, "1d", DAY), **extra}]
    reasons = set()
    value, _, grade = e.project(rows, _caps(rows), e._spans(rows), "claude", "max", reasons=reasons)
    assert (value, grade) == (30_440_000, "low")
    assert why in reasons


def test_unidentified_family_share_reports_only_a_public_reason():
    rows = [_cycle(50, {OPUS: 2, FABLE: 1}, day=d) for d in range(1, 5)]
    reasons = set()
    assert e.project(rows, _caps(rows), e._spans(rows), "claude", "max", reasons=reasons)[2] == "low"
    assert reasons == {"mix"}
