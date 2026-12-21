"""Model limits and strength of evidence on measured plan meters."""

import json

import pytest

from app.plan_usage import estimates as e

from .test_models_accuracy import WEEK, _cycle


def test_model_limit_binds_its_measured_group_even_when_reported_first():
    model = "gpt-5.4"
    rows = [_cycle(50, {name: usd}, key, day=d)
            for key, name, usd in (("m:gpt_5_4_weekly", model, 3.5), ("main:7d", model, 7),
                                   ("other:7d", "gpt-5.4-mini", 14)) for d in range(1, 5)]
    models = {m["model"]: m for m in e._by_model(rows, e._spans(rows), "chatgpt", "pro")}
    main = models[model]
    assert main["windows"]["main:7d"]["usable_usd"] == 7
    assert main["windows"]["main:7d"]["usable_tokens"] == 7000
    assert (main["possible_usd"], main["possible_tokens"], main["confidence"]) == (30.44, 30440, "high")
    assert models["gpt-5.4-mini"]["possible_usd"] == round(28 * e.MONTH / WEEK, 4)


@pytest.mark.parametrize("uncertain,grade", [(1, "high"), (5, "medium"), (11, "low")])
def test_uncertain_weight_uses_quota_not_the_number_of_flagged_days(uncertain, grade):
    rows = [_cycle(50, {"a": 2}, day=d, uncertain=True, uncertain_pct=uncertain) for d in range(1, 5)]
    assert e.capacity(rows)["confidence"] == grade
    (model,) = e._by_model(rows, e._spans(rows), "claude", "max")
    assert model["confidence"] == grade


@pytest.mark.parametrize("flag", ["offsite_pct", "unmetered"])
def test_small_quantified_uncertainty_cannot_hide_untrusted_evidence(flag):
    rows = [_cycle(50, {"a": 2}, day=d, uncertain=True, uncertain_pct=1) for d in range(1, 5)]
    rows[0][flag] = 1
    (model,) = e._by_model(rows, e._spans(rows), "claude", "max")
    assert model["confidence"] == "low"
    assert e.capacity(rows)["limited"]


def test_tiny_model_contributions_do_not_inherit_the_whole_days_evidence():
    parts = [e._parts(_cycle(50, {"a": n, "b": 50 - n}, day=d))[0]
             for d, n in enumerate([2, 4] * 4, 1)]
    fits = e.model_values(parts)
    assert fits["a"]["confidence"] == "low"
    assert fits["b"]["confidence"] == "high"


def test_zero_movement_parts_cannot_establish_a_window():
    row = _cycle(50, {"a": 2})
    row["parts"] = json.dumps([{**e._parts(row)[0], "pct": 0}])
    assert e.capacity([row]) is None
