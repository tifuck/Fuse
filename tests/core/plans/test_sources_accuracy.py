"""Only provider evidence can identify a plan's meter and completed usage."""
import asyncio

import httpx

from app.plan_usage import cycles, windows
from app.sources import grok, lyber, pool_pick, zai


def test_grok_paid_spend_still_guards_the_pool_but_is_not_plan_quota():
    cfg = {"currentPeriod": {"type": "MONTH"}, "onDemandUsed": {"val": 60}, "onDemandCap": {"val": 80}}
    billing = grok.parse_billing_payload(cfg)
    assert windows.normalize(billing) == []
    assert pool_pick.grok_usage_percent({}, {"billing": billing}) == 75
    assert grok.apply_usage_guard({}, {}, billing)[2] == 75
    with_plan = grok.parse_billing_payload({**cfg, "creditUsagePercent": 0})
    assert windows.normalize(with_plan)[0]["pct"] == 0
    assert pool_pick.grok_usage_percent({}, {"billing": with_plan}) == 0


def test_zai_unknown_limits_never_inherit_durations_from_reset_order():
    limits = [{"type": "CREDIT_LIMIT", "unit": 3, "number": 5.5, "percentage": 80},
              {"type": "TOKENS_LIMIT", "percentage": 98, "nextResetTime": 1_900_000_000_000}]
    parsed = zai.parse_quota_payload({"limits": limits})
    assert zai.billing_has_subscription(parsed) and windows.normalize(parsed) == []
    limits.append({"type": "CREDIT_LIMIT", "unit": 6, "number": 1, "percentage": 15})
    parsed = zai.parse_quota_payload({"limits": limits})
    assert [(w["k"], w["pct"]) for w in windows.normalize(parsed)] == [("7d", 15)]
    assert pool_pick.zai_usage_percent({"billing": parsed}) == 98


def test_lyber_balance_includes_prepaid_so_it_cannot_measure_plan_capacity(monkeypatch):
    async def get(client, url, **kwargs):
        data = {"credits": {"available_micro_usdc": 90}, "limits": {"account": {"committed_micro": 10},
                "month_start": "2027-02-01T00:00:00Z"}, "serving-limits": {"requests_per_minute": 300}}
        return httpx.Response(200, json=data[url.rsplit("/", 1)[-1]])

    monkeypatch.setattr(httpx.AsyncClient, "get", get)
    usage, err = asyncio.run(lyber.read_usage("test"))
    assert not err and usage["plan_type"] == "pro"
    (meter,) = windows.normalize(usage)
    assert (meter["pct"], meter["span"]) == (10, 28 * 86400)
    assert not cycles._belongs("lyber", cycles._meter("lyber", meter["k"]), "model")
