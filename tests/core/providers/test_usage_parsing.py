"""Usage normalization: every usage shape a provider sends becomes the same
token, cache and cost fields, and cumulative stream snapshots merge without
freezing early counts or double-counting reasoning.

These feed billing: a wrong output_tokens or cost is a money error.
"""
import pytest

from app.proxy import merge_usage, usage_from_obj


def _u(usage, **top):
    return usage_from_obj({"usage": usage, **top})


@pytest.mark.parametrize("usage,expected", [
    # OpenAI Chat Completions: reasoning inside completion, cache read in details.
    ({"prompt_tokens": 100, "completion_tokens": 30, "total_tokens": 130,
      "prompt_tokens_details": {"cached_tokens": 40}, "completion_tokens_details": {"reasoning_tokens": 10}},
     {"prompt_tokens": 100, "output_tokens": 30, "visible_tokens": 20, "reasoning_tokens": 10,
      "cached_tokens": 40, "total_tokens": 130}),
    # OpenAI Responses names.
    ({"input_tokens": 50, "output_tokens": 8, "input_tokens_details": {"cached_tokens": 5},
      "output_tokens_details": {"reasoning_tokens": 3}},
     {"prompt_tokens": 50, "output_tokens": 8, "visible_tokens": 5, "cached_tokens": 5, "total_tokens": 58}),
    # Anthropic-style cache names; prompt already includes reads and writes.
    ({"prompt_tokens": 100, "completion_tokens": 5, "cache_read_input_tokens": 60, "cache_creation_input_tokens": 30},
     {"cached_tokens": 60, "cache_write_tokens": 30, "total_tokens": 105}),
    # xAI: reasoning reported apart from completion, total says so.
    ({"prompt_tokens": 10, "completion_tokens": 5, "reasoning_tokens": 20, "total_tokens": 35},
     {"output_tokens": 25, "visible_tokens": 5, "reasoning_tokens": 20, "total_tokens": 35}),
    # Kimi / OpenRouter / MiMo: total = prompt + completion, reasoning inside.
    ({"prompt_tokens": 10, "completion_tokens": 30, "total_tokens": 40,
      "completion_tokens_details": {"reasoning_tokens": 20}},
     {"output_tokens": 30, "visible_tokens": 10, "total_tokens": 40}),
    # No total and reasoning > completion: the counts can only be disjoint.
    ({"prompt_tokens": 10, "completion_tokens": 4, "completion_tokens_details": {"reasoning_tokens": 9}},
     {"output_tokens": 13, "visible_tokens": 4, "total_tokens": 23}),
    # A total above prompt + output keeps the extra generated tokens.
    ({"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 40},
     {"output_tokens": 30, "total_tokens": 40}),
    # Cache counts can never exceed the prompt they are part of.
    ({"prompt_tokens": 10, "completion_tokens": 1, "prompt_tokens_details": {"cached_tokens": 50, "cache_write_tokens": 9}},
     {"cached_tokens": 10, "cache_write_tokens": 0}),
    # Garbage values read as zero, never as a huge or negative count.
    ({"prompt_tokens": True, "completion_tokens": float("nan"), "total_tokens": 10**30},
     {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}),
])
def test_every_usage_shape_normalizes_to_the_same_fields(usage, expected):
    got = _u(usage)
    assert {k: got[k] for k in expected} == expected
    assert got["usage_status"] == "complete"


@pytest.mark.parametrize("usage,top,micros", [
    ({"cost": 0.0021}, {}, 2100),
    ({"cost": "0.5"}, {}, 500_000),
    ({"cost_in_nano_usd": 1_500_000}, {}, 1500),
    ({"cost_in_usd_ticks": 31_000}, {}, 3),  # 10 billion ticks per USD, rounded
    ({"cost_micros": 77}, {}, 77),
    ({"cost": {"amount": 12, "currency": "cents"}}, {}, 120_000),
    # Half a micro rounds up, never to the even neighbour (float round gives 2).
    ({"cost": 0.0000025}, {}, 3),
    ({"cost": "0.0000025"}, {}, 3),
    ({"cost": {"amount": 0.00025, "currency": "cents"}}, {}, 3),
    ({"cost_in_nano_usd": 2_500}, {}, 3),
    ({"cost_in_nano_usd": False, "cost_in_usd_ticks": "25000"}, {}, 3),
    ({"cost_micros": "8999999999999999"}, {}, 8_999_999_999_999_999),
    ({"cost": {"amount": 1, "currency": "USD"}}, {}, 1_000_000),
    # Another currency is not dollars: the cost is unknown, not 1 USD.
    ({"cost": {"amount": 1, "currency": "eur"}}, {}, None),
    ({"cost": {"amount": 1, "currency": "eur"}, "cost_usd": 1.08}, {}, 1_080_000),
    ({}, {"cost": 0.01}, 10_000),  # top-level cost beside the usage dict
    ({"estimated_cost": 0.0000268}, {}, 27),  # DeepInfra
    # Venice: a call paid in DIEM ($1 of usage each) reports usd 0 beside it.
    ({}, {"cost": {"diem": 0.0005, "usd": 0}}, 500),
    ({}, {"cost": {"diem": 0, "usd": 0.00042}}, 420),
    ({"cost": -1}, {}, None),
    ({"cost": float("inf")}, {}, None),
    ({}, {}, None),
])
def test_reported_cost_shapes_become_exact_micros(usage, top, micros):
    assert _u({"prompt_tokens": 1, **usage}, **top)["cost_micros"] == micros


@pytest.mark.parametrize("key", ["cost_in_nano_usd", "cost_in_usd_ticks", "cost_micros"])
def test_invalid_integer_costs_fall_through_but_zero_is_a_reported_cost(key):
    for bad in (-1, -0.5, False, "bad", float("inf"), 10**400):
        assert _u({key: bad})["cost_micros"] is None
        assert _u({key: bad, "cost": 0.0021})["cost_micros"] == 2100
    assert _u({key: 0, "cost": 0.0021})["cost_micros"] == 0


def test_nanogpt_cost_is_read_from_its_pricing_block_and_zero_means_subscription():
    paid = _u({"prompt_tokens": 100, "completion_tokens": 5, "cache_read_input_tokens": 40,
               "prompt_tokens_details": {"cached_tokens": 7}},
              x_nanogpt_pricing={"cost": 0.0021, "paymentSource": "USD"})
    # NanoGPT documents its Anthropic-style counts as authoritative.
    assert (paid["cost_micros"], paid["cached_tokens"]) == (2100, 40)

    covered = _u({"prompt_tokens": 100, "completion_tokens": 5}, x_nanogpt_pricing={"cost": 0})
    # Subscription-covered calls report $0: leave them to the price estimate.
    assert covered["cost_micros"] is None


def test_opencode_go_plan_usage_costs_its_list_price():
    go = _u({"prompt_tokens": 100, "completion_tokens": 5, "cost": "0",
             "opencode": {"billing_source": "go", "list_cost": 0.0012}})
    assert go["cost_micros"] == 1200
    unlisted = _u({"prompt_tokens": 100, "completion_tokens": 5, "cost": "0", "opencode": {"billing_source": "go-plus"}})
    assert unlisted["cost_micros"] is None  # left to the estimate
    balance = _u({"prompt_tokens": 100, "completion_tokens": 5, "cost": 0.0012,
                  "opencode": {"billing_source": "balance", "list_cost": 0.0012}})
    assert balance["cost_micros"] == 1200


def test_cache_status_tells_a_reported_zero_from_a_missing_field():
    assert _u({"prompt_tokens": 5, "prompt_tokens_details": {"cached_tokens": 0}})["cache_usage_status"] == "known"
    assert _u({"prompt_tokens": 5, "cache_read_input_tokens": 0})["cache_usage_status"] == "known"
    assert _u({"prompt_tokens": 5})["cache_usage_status"] == "unknown"


@pytest.mark.parametrize("nested,outer,anthropic,nanogpt,expected", [
    (None, 7, 9, False, 7),
    (None, None, 9, False, 9),
    (0, 7, 9, False, 0),
    (None, 0, 9, False, 0),
    (5, 7, None, True, 5),
    (5, 7, 0, True, 0),
])
def test_cache_counts_use_first_non_null_value(nested, outer, anthropic, nanogpt, expected):
    usage = _u({"prompt_tokens": 100,
                "prompt_tokens_details": {"cached_tokens": nested, "cache_write_tokens": nested},
                "cached_tokens": outer, "cache_write_tokens": outer,
                "cache_read_input_tokens": anthropic, "cache_creation_input_tokens": anthropic},
               x_nanogpt_pricing={} if nanogpt else None)
    assert (usage["cached_tokens"], usage["cache_write_tokens"]) == (expected, expected)
    assert usage["cache_usage_status"] == "known"


def test_no_usage_is_an_explicit_unknown_with_zero_tokens():
    empty = usage_from_obj({"choices": []})
    assert empty["usage_status"] == "unknown" and empty["cache_usage_status"] == "unknown"
    assert empty["cost_micros"] is None
    assert all(v == 0 for k, v in empty.items() if k.endswith("_tokens"))


@pytest.mark.parametrize("completion,output,visible", [(30, 30, 10), (10, 30, 10), (30, 50, 30)])
def test_stream_visible_tokens_follow_late_reasoning_breakdown(completion, output, visible):
    early = _u({"prompt_tokens": 100, "completion_tokens": 30})
    final = _u({"prompt_tokens": 100, "completion_tokens": completion, "total_tokens": 100 + output,
                "completion_tokens_details": {"reasoning_tokens": 20}})
    for merged in (merge_usage(early, final), merge_usage(final, early)):
        assert (merged["visible_tokens"], merged["reasoning_tokens"], merged["output_tokens"]) == (visible, 20, output)


def test_stream_snapshots_merge_as_cumulative_maxima_not_sums():
    early = _u({"prompt_tokens": 100, "completion_tokens": 3})
    final = _u({"prompt_tokens": 100, "completion_tokens": 40, "prompt_tokens_details": {"cached_tokens": 60}},
               cost=0.002)

    merged = merge_usage(early, final)

    assert (merged["prompt_tokens"], merged["completion_tokens"], merged["cached_tokens"]) == (100, 40, 60)
    assert merged["cost_micros"] == 2000 and merged["cache_usage_status"] == "known"
    # A later snapshot without the cache split or cost never downgrades them.
    later = merge_usage(merged, _u({"prompt_tokens": 100, "completion_tokens": 40}))
    assert later["cache_usage_status"] == "known" and later["cost_micros"] == 2000
    # An empty first side takes the other whole; an empty extra changes nothing.
    assert merge_usage({}, final) == final and merge_usage(final, None) == final
