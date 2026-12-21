"""How providers charge a plan's quota, where one percent is not always worth
the same: limited-time offers, peak hours, and models a plan leaves out or
caps. cycles.py uses these to count usage at the plan's standard rate, so a
2x week does not look like a bigger plan.

What a model costs in quota is not here: that is measured (views.model_values).
A reset, granted or bought, needs no rule either: cycles.py sees it.

OFFERS are the ones known when this was written. An admin adds the next one on
/admin/pricing (`plan_offers`), without a release.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import NamedTuple

from .. import db


class Offer(NamedTuple):
    provider: str
    starts_at: str
    ends_at: str
    factor: float  # how much further quota goes: 2 when use counts half
    label: str
    models: str = ""  # comma-separated parts of model names; blank is every model
    url: str = ""
    id: int | None = None


OFFERS = (
    # "what you use counts half as much toward your five-hour and weekly limits"
    Offer("claude", "2026-12-21T19:00:00Z", "2027-01-04T00:00:00Z", 2.0, "Holiday 2x usage", "",
          "https://support.claude.com/en/articles/19096155-holiday-2026-usage-promotion"),
    # Days are given without a time zone: read as UTC+8, like Z.AI's peak hours.
    Offer("zai", "2026-11-23T16:00:00Z", "2026-12-24T16:00:00Z", 2.0, "GLM-5.3-Flash at half rate", "glm-5.3-flash",
          "https://docs.z.ai/devpack/overview"),
)
# Weekday UTC hours that cost more quota, and how much more than the rest of
# the week. Z.AI: 14:00-18:00 UTC+8 at the full rate, half of it otherwise.
PEAK = {"zai": (range(6, 10), 2.0)}
# Models that run on paid credits, not on the plan's quota.
OUTSIDE_PLAN = {("claude", "pro"): ("fable",), ("claude", "team"): ("fable",)}
# The share of a weekly limit one model family may use.
MODEL_SHARE = {(("claude", tier)): {"fable": 0.5} for tier in ("max", "ultra", "team_premium")}


def offers() -> list[Offer]:
    return [*OFFERS, *(Offer(r["provider"], r["starts_at"], r["ends_at"], float(r["factor"]), r["label"], r["models"], "", int(r["id"]))
                       for r in db.fetchall("SELECT * FROM plan_offers ORDER BY starts_at, id"))]


def digest(rows: list[Offer]) -> str:
    """Changes when an offer does: every kept cycle is then measured again."""
    return hashlib.sha256(repr([r[:4] + (r.models,) for r in rows]).encode()).hexdigest()[:12]


def _names(models: str) -> list[str]:
    return [m.strip().lower() for m in models.split(",") if m.strip()]


def gain(rows: list[Offer], provider: str):
    """How much further quota went for a model at a time (ISO, UTC). Offers
    that overlap do not multiply."""
    mine = [(r.starts_at, r.ends_at, r.factor, _names(r.models)) for r in rows if r.provider == provider]

    def at(model: str, when: str) -> float:
        name = model.lower()
        return max((factor for start, end, factor, names in mine
                    if start <= when < end and (not names or any(n in name for n in names))), default=1.0)

    return at


def is_peak(provider: str, t: float) -> bool:
    if provider not in PEAK:
        return False
    when = datetime.fromtimestamp(t, timezone.utc)
    return when.weekday() < 5 and when.hour in PEAK[provider][0]


def outside_plan(provider: str, tier: str | None, model: str) -> bool:
    return any(name in model.lower() for name in OUTSIDE_PLAN.get((provider, tier), ()))


def model_share(provider: str, tier: str, model: str) -> float:
    return next((share for name, share in MODEL_SHARE.get((provider, tier), {}).items() if name in model.lower()), 1.0)


def add(provider: str, label: str, models: str, starts_at: str, ends_at: str, factor: float) -> None:
    db.execute("INSERT INTO plan_offers (provider, label, models, starts_at, ends_at, factor) VALUES (?,?,?,?,?,?)",
               (provider, label, models, starts_at, ends_at, factor))


def remove(offer_id: int) -> None:
    db.execute("DELETE FROM plan_offers WHERE id=?", (offer_id,))
