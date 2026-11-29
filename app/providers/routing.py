"""Upstream provider routing shared by the aggregators that let a user steer
which host serves a model (OpenRouter, NanoGPT): the precision floor and the
provider order, and how a provider's published stats rank it.

Sorts: "" leaves the choice to the aggregator's own balanced routing; "price",
"throughput" and "latency" are its native sorts; "quality" is Fuse's own
order (highest published precision, healthy, then cheapest) sent as an
explicit provider order, so the aggregator still falls back down the list.
"""
from __future__ import annotations

import asyncio
import math

SORTS = ("", "price", "throughput", "latency", "quality")
# Precision floor -> the quantizations a provider may serve ("fp8" also
# covers mxfp8 on OpenRouter). Unpublished ("unknown") is a separate choice.
PRECISIONS = {"fp8": ("fp8", "fp16", "bf16", "fp32"), "fp16": ("fp16", "bf16", "fp32")}
_TIER = {"fp32": 4, "bf16": 4, "fp16": 4, "fp8": 3, "int8": 2, "fp6": 1}
UNKNOWN_TIER = 3  # unpublished: closed labs serving their own weights, or hosts that say nothing
HEALTHY_UPTIME = 95.0
ORDER_MAX = 20


def clean_sort(value) -> str:
    return value if value in SORTS else ""


def clean_floor(value) -> str | None:
    return value if value in PRECISIONS else None


def precision_ok(quantization: str, floor: str | None, allow_unknown: bool = True) -> bool:
    """Whether a provider serving this quantization ("" when it publishes
    none) clears the floor."""
    if floor not in PRECISIONS:
        return True
    q = (quantization or "unknown").lower()
    if q == "unknown":
        return allow_unknown
    return q.removeprefix("mx") in PRECISIONS[floor]


def quantizations(floor: str | None, allow_unknown: bool = True) -> list[str] | None:
    """The `quantizations` allowlist a floor sends, or None for no filter."""
    if floor not in PRECISIONS:
        return None
    return list(PRECISIONS[floor]) + (["unknown"] if allow_unknown else [])


def precision_tier(quantization: str) -> int:
    q = (quantization or "").lower().removeprefix("mx")
    if not q or q == "unknown":
        return UNKNOWN_TIER
    return _TIER.get(q, 0)  # fp4, int4, nvfp4 and anything smaller


def blended(row: dict) -> float:
    """Price per million tokens at a 3:1 input:output mix; inf when unknown."""
    i, o = row.get("input"), row.get("output")
    if i is None and o is None:
        return math.inf
    return (3 * (i or 0) + (o or 0)) / 4


def healthy(row: dict) -> bool:
    up = row.get("uptime")
    return row.get("up", True) is not False and row.get("verified") != "failed" and (up is None or up >= HEALTHY_UPTIME)


def _key(sort: str):
    if sort == "throughput":
        return lambda r: (not r.get("up", True), -(r.get("throughput") or 0), blended(r))
    if sort == "latency":
        lat = lambda r: r["latency"] if r.get("latency") is not None else math.inf
        return lambda r: (not r.get("up", True), lat(r), blended(r))
    if sort == "quality":
        return lambda r: (not healthy(r), -precision_tier(r.get("quantization") or ""), blended(r),
                          -(r.get("throughput") or 0))
    return lambda r: (not r.get("up", True), blended(r), r.get("name", "").lower())


def ranked(rows: list[dict], sort: str) -> list[dict]:
    """Rows in the order this sort tries them (balanced shows price order)."""
    return sorted(rows, key=_key(sort))


async def bounded(coro, seconds: float = 3.0):
    """Await a cached fetch for at most `seconds`; it keeps running (and
    fills its cache) when this gives up. None on timeout."""
    task = asyncio.ensure_future(coro)
    try:
        return await asyncio.wait_for(asyncio.shield(task), seconds)
    except asyncio.TimeoutError:
        return None
