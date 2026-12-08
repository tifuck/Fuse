"""The provider registry: the one list of providers. Every per-provider list
Fuse keeps (source builders, labels, pool kinds, claim order, ...) is derived
from it."""
from __future__ import annotations

import importlib
from functools import cache

from .builtin import BUILTIN
from .spec import ProviderSpec

_BY_ID = {s.id: s for s in BUILTIN}


def specs() -> tuple[ProviderSpec, ...]:
    return BUILTIN


def get(type_id: str) -> ProviderSpec | None:
    return _BY_ID.get(type_id)


def pools() -> tuple[ProviderSpec, ...]:
    return tuple(s for s in BUILTIN if s.pool)


def pool_kinds() -> tuple[str, ...]:
    return tuple(s.id for s in pools())


def claim_order() -> tuple[ProviderSpec, ...]:
    """Providers that claim model ids by name: hard claims first, then soft."""
    return tuple(s for s in BUILTIN if s.claim == "hard") + tuple(s for s in BUILTIN if s.claim == "soft")


def billing(type_id: str, model: str = "") -> str:
    """How one provider's usage is paid for: "subscription" (a plan; its cost
    is the API-equivalent value), "paid" (billed per token) or "free" (local
    servers). A provider with a subscription model group splits by model."""
    spec = _BY_ID.get(type_id)
    if spec is None:
        return "free"
    if spec.billing:
        return spec.billing
    if spec.model_group and any(group == "subscription" for group, *_ in spec.model_groups):
        return "subscription" if spec.model_group(model) == "subscription" else "paid"
    if spec.group == "subscription":
        return "subscription"
    return "free" if spec.group == "local" else "paid"


@cache
def builder(type_id: str):
    mod, _, attr = _BY_ID[type_id].builder.partition(":")
    return getattr(importlib.import_module(f"app.sources.{mod}"), attr)
