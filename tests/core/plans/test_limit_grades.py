"""Only limits relevant to the projected workload can weaken a month."""

import json

import pytest

from app import db
from app.plan_usage import catalog, estimates as e, views
from tests.core.auth._support import sign_in, web_client
from tests.core.plans._support import account, at, reading
from tests.core.plans.test_views_accuracy import DAY as MINUTES_PER_DAY, _cycle as save_cycle, plan

from .test_models_accuracy import DAY, FABLE, OPUS, WEEK, _cycle


def _sample(k, span, day, usd, *, pct=50, matched=1, model="main", tail=0, **extra):
    cost = pct * usd / 100
    mix = {model: cost * (1 - tail)}
    if tail:
        mix["other"] = cost * tail
    return {**_cycle(pct, mix, k, span, day, **extra), "pct_total": pct / matched, "clean": True}


def _project(rows, provider="chatgpt", tier="plus", expected=()):
    caps = views._caps(rows)
    value, _, quality = views._projection(rows, caps, e._spans(rows), provider, tier, expected)
    return value, quality, caps


def test_month_uses_the_week_not_the_loose_short_meter_or_a_rare_model():
    weeks = [_sample("7d", WEEK, i + 1, usd, pct=57.5, matched=.86, tail=.02)
             for i, usd in enumerate((90, 111, 120, 123, 141, 141))]
    short = [_sample("5h", 18000, i % 12 + 1, usd, pct=1826 / 28, matched=.73, tail=.01,
                     uncertain_pct=10) for i, usd in enumerate([10, 56.8] + [18] * 26)]
    value, quality, caps = _project(weeks + short)
    assert caps["5h"]["confidence"] == "low"
    assert caps["7d"]["confidence"] == "medium"
    assert value == round(121e6 * e.MONTH / WEEK)
    assert quality["reasons"] == ["variable"]
    assert quality["confidence"] == "medium" and not quality["limited"]
    assert quality["binding"] == ["7d"]


@pytest.mark.parametrize("busy_usd,grade", [(102, "medium"), (170, "low")])
def test_repeated_clean_days_must_confirm_the_rate_before_busy_days_can_help(busy_usd, grade):
    rows = [_sample("7d", WEEK, d, 100, uncertain_pct=0) for d in range(1, 4)]
    rows += [_sample("7d", WEEK, d, busy_usd, uncertain_pct=50) for d in range(4, 10)]
    value, quality, _ = _project(rows)
    assert value == round(round((100 + 2 * busy_usd) / 3, 4) * 1e6 * e.MONTH / WEEK)
    assert quality["confidence"] == grade and "uncertain" in quality["reasons"]
    assert "sparse" not in quality["reasons"]


@pytest.mark.parametrize("usd", [3, 4])
def test_minor_mix_difference_cannot_hide_a_tight_or_near_limit(usd):
    rows = [_sample("7d", WEEK, d, 121, tail=.02) for d in range(1, 5)]
    rows += [_sample("5h", 18000, d, usd, matched=.73) for d in range(1, 5)]
    value, quality, _ = _project(rows)
    assert value == round(min(121 / WEEK, usd / 18000) * e.MONTH * 1e6)
    assert quality["confidence"] == "low" and "coverage" in quality["reasons"]


def test_a_material_unmeasured_mix_and_an_explicit_family_cap_stay_limited():
    rows = [_sample("7d", WEEK, d, 121, tail=.3) for d in range(1, 5)]
    rows += [_sample("5h", 18000, d, 30) for d in range(1, 5)]
    _, quality, _ = _project(rows)
    assert quality["confidence"] == "low" and "mix" in quality["reasons"]
    rows = [_cycle(50, {OPUS: 49, FABLE: 1}, day=d) for d in range(1, 5)]
    value, quality, _ = _project(rows, "claude", "max")
    assert value == round(50e6 * e.MONTH / WEEK)
    assert quality["confidence"] == "low" and quality["reasons"] == ["mix"]


@pytest.mark.parametrize("provider,tier,model,key,missing", [
    ("chatgpt", "plus", "gpt-mini", "m:gpt_weekly", False),
    ("chatgpt", "plus", "gpt", "m:codex_spark_5_hour", False),
    ("chatgpt", "plus", "gpt-spark", "m:codex_spark_5_hour", True),
    ("chatgpt", "plus", "gpt", "m:unknown", True),
    ("chatgpt", "plus", "gpt", "5h", True),
    ("claude", "pro", OPUS, "m:seven_day_fable", False),
    ("claude", "max", OPUS, "m:seven_day_opus", True),
])
def test_unmeasured_limits_follow_the_workload_without_naming_private_models(provider, tier, model, key, missing):
    rows = [_sample("7d", WEEK, d, 100, model=model) for d in range(1, 5)]
    _, quality, _ = _project(rows, provider, tier, {key, "7d"})
    assert quality["limited"] is missing
    assert quality["reasons"] == (["missing"] if missing else [])
    assert "m:" not in json.dumps(quality)
    (single,) = e._by_model(rows, e._spans(rows), provider, tier, expected_keys={key, "7d"})
    assert single["limited"] is missing


def test_api_keeps_the_short_warning_local_to_its_window(plan):
    uid, cid = account("chatgpt", uid=plan[0])
    with db.tx() as conn:
        catalog.note_plan(conn, cid, "chatgpt", "plus", at(-30 * MINUTES_PER_DAY))
        pid = catalog.match(conn, "chatgpt", "plus")
    for d, usd in enumerate((90, 111, 120, 123, 141, 141), 1):
        save_cycle((uid, cid, pid), (d, 50, usd / 2, 1), provider="chatgpt", model="main")
        save_cycle((uid, cid, pid), (d, 50, 9.55, 1), provider="chatgpt", model="main", k="5h", span=18000)
    save_cycle((uid, cid, pid), (7, 6, 7.26, 1), provider="chatgpt", model="other")
    db.execute("UPDATE quota_cycles SET pct_total=pct_clean / CASE WHEN k='5h' THEN .73 ELSE .86 END WHERE credential_id=?", (cid,))
    with web_client() as client:
        sign_in(client, uid)
        (tier,) = client.get("/plans.json?view=compare").json()["tiers"]
        month = next(a["month"] for a in client.get("/plans.json").json()["accounts"] if a["id"] == cid)
    assert tier["by_window"]["5h"]["confidence"] == "low"
    for item in (tier, month):
        assert item["possible_usd"] == round(121 * e.MONTH / WEEK, 4)
        assert item["binding"] == ["7d"] and item["confidence"] == "medium"
        assert item["reasons"] == ["variable"] and not item["limited"]


def test_unused_private_limits_do_not_leak_into_a_tier_or_account(plan):
    uid, cid, _ = plan
    for day in range(1, 5):
        save_cycle(plan, (day, 50, 5, 1))
    week = {"k": "7d", "span": WEEK, "pct": 10}
    reading(cid, 5 * MINUTES_PER_DAY, [week, {**week, "k": "m:seven_day_fable"}])
    with web_client() as client:
        sign_in(client, uid)
        full = client.get("/plans.json").json()
        assert not full["accounts"][0]["month"]["limited"]
        (tier,) = client.get("/plans.json?view=compare").json()["tiers"]
        assert tier["confidence"] == "high" and not tier["limited"]
        assert tier["binding"] == ["7d"] and not tier["models"][0]["limited"]
    other, _ = account()
    public = views.page(other, False, compare_only=True)["tiers"][0]
    assert public["binding"] == ["7d"] and "fable" not in json.dumps(public)


def test_tiny_model_still_binds_through_its_own_meter():
    rows = [_cycle(50, {OPUS: 49, FABLE: 1}, day=d) for d in range(1, 5)]
    rows.append(_cycle(50, {FABLE: .1}, "m:seven_day_fable"))
    value, quality, _ = _project(rows, "claude", "max")
    assert value == round(10e6 * e.MONTH / WEEK)
    assert quality["confidence"] == "low" and quality["binding"] == ["model"]
    assert "fable" not in json.dumps(quality)


def test_a_single_model_does_not_inherit_another_models_poor_coverage():
    rows = [_sample("7d", WEEK, day, 100, model="a" if day < 5 else "b", matched=1 if day < 5 else .5)
            for day in range(1, 9)]
    _, total, _ = _project(rows)
    assert total["limited"]
    models = {m["model"]: m for m in e._by_model(rows, e._spans(rows), "chatgpt", "plus")}
    assert not models["a"]["limited"] and models["a"]["confidence"] == "high"
    assert models["b"]["limited"] and models["b"]["reasons"] == ["coverage"]


@pytest.mark.parametrize("provider,tier", [(p, t) for p, t, *_ in catalog.SEED])
def test_catalog_limit_shapes(provider, tier):
    if provider in {"devin", "routerplus", "lyber"}:
        if provider == "lyber":
            assert not views._evidence({**_sample("plan", 30 * DAY, 1, 100), "provider": provider})
        value, quality, _ = _project([], provider, tier)
        assert value is None and quality["confidence"] != "high"
        return
    groups = [("gemini:", "gemini"), ("claude_gpt:", OPUS)] if provider == "antigravity" else [("", "main")]
    key, span = "7d", WEEK
    if provider in {"kimi", "opencode_go", "ollama", "mimo"}:
        key, span = "30d", 30 * DAY
    if provider in {"grok", "cursor"}:
        key, span = "plan", 30 * DAY
    rows = []
    for prefix, model in groups:
        for day in range(1, 5):
            rows.append(_sample(prefix + key, span, day, span / DAY, model=model, mixed=False))
            if provider in {"zai", "claude", "chatgpt", "kimi", "opencode_go", "antigravity", "nanogpt"}:
                k, seconds = ("1d", DAY) if provider == "nanogpt" else ("5h", 18000)
                rows.append(_sample(prefix + k, seconds, day, 10, model=model, tail=.01, matched=.7, mixed=False))
    for row in rows:
        row["provider"] = provider
    value, quality, _ = _project(rows, provider, tier, {c["k"] for c in rows})
    assert value == 30_440_000 * len(groups)
    assert quality["confidence"] == "high" and not quality["reasons"]
    assert quality["binding"] == [key]
