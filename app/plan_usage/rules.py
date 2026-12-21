"""How providers charge a plan's quota. Offers are reduced burn, not larger
limits: applying one as well as a change of denominator would count it twice.
Resets and observed limits belong to the readings, not this table.

An admin can add offers on /admin/pricing (`plan_offers`). Keep the scope
alongside each row, not in the public label or model names. Old rows without
scope keep their provider-wide meaning.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime, timezone
from math import isfinite
from typing import NamedTuple

from .. import db


class Offer(NamedTuple):
    provider: str
    starts_at: str
    ends_at: str
    factor: float  # how much further quota goes: 2 when use counts half
    label: str
    models: str = ""
    url: str = ""
    id: int | None = None
    credential_id: int | None = None
    tier: str = ""
    window: str = ""
    weekdays: str = "1234567"  # ISO weekdays, UTC
    start_hour: int = 0
    end_hour: int = 24
    offpeak: bool = False  # complement of the entire weekly schedule
    stack: bool = False
    builtin: str = ""
    enabled: bool = True
    overrides: tuple[tuple[int, bool], ...] = ()


_HOLIDAY = "claude-holiday-2026"
_CUTOFF = "2026-12-21T18:00:00Z"
_PERSONAL = ("pro", "max", "ultra")
_TEAM = ("team", "team_premium")
_HOLIDAY_TIERS = _PERSONAL + _TEAM + ("enterprise", "enterprise_premium")
_PREFIX = "plan-offer:v1:"
OFFERS = (
    Offer("claude", "2026-12-21T19:00:00Z", "2027-01-04T00:00:00Z", 2.0, "Holiday 2x usage", "",
          "https://support.claude.com/en/articles/19096155-holiday-2026-usage-promotion", builtin=_HOLIDAY),
    # Days are given without a time zone: read as UTC+8, like Z.AI's peak hours.
    Offer("zai", "2026-11-23T16:00:00Z", "2026-12-24T16:00:00Z", 2.0, "GLM-5.3-Flash at half rate", "glm-5.3-flash",
          "https://docs.z.ai/devpack/overview", builtin="zai-flash-2026"),
)
# A permanent tariff, independent of offers. Z.AI: 14:00-18:00 UTC+8 at the
# full rate on weekdays, half of it otherwise. Capacity is in off-peak units.
PEAK = {"zai": (range(6, 10), 2.0)}
OUTSIDE_PLAN = {("claude", tier): ("fable",) for tier in ("pro", "team", "enterprise")}
MODEL_SHARE = {("claude", tier): {"fable": 0.5} for tier in ("max", "ultra", "team_premium")}


def offers(*, include_disabled: bool = False) -> list[Offer]:
    rows = []
    settings = db.fetchall("SELECT key, value FROM schema_meta WHERE key LIKE ? ORDER BY key", (_PREFIX + "builtin:%",))
    for offer in OFFERS:
        key = _PREFIX + "builtin:" + offer.builtin
        enabled = not any(s["key"] == key and s["value"] == "off" for s in settings)
        if enabled or include_disabled:
            overrides = tuple((int(s["key"][len(key) + 1:]), s["value"] == "on") for s in settings
                              if s["key"].startswith(key + ":"))
            rows.append(offer._replace(enabled=enabled, overrides=overrides))
    # One snapshot: an edit must never pair a new factor with a previous
    # scope, or a just-deleted account rule with a missing (global) scope.
    for r in db.fetchall("""SELECT p.*, m.value AS scope FROM plan_offers p
                            LEFT JOIN schema_meta m ON m.key=CONCAT(?, p.id) ORDER BY p.starts_at, p.id""", (_PREFIX,)):
        rows.append(Offer(r["provider"], r["starts_at"], r["ends_at"], float(r["factor"]), r["label"], r["models"],
                          id=int(r["id"]), **json.loads(r["scope"] or "{}")))
    return rows


def digest(rows: list[Offer]) -> str:
    """Changes when an offer does: every kept cycle is then measured again."""
    return hashlib.sha256(repr((rows, _CUTOFF, _HOLIDAY_TIERS, PEAK, OUTSIDE_PLAN, MODEL_SHARE)).encode()).hexdigest()[:12]


def _family(name: str, family: str) -> bool:
    return name == family or name.startswith((family + "-", family + ".", family + "_"))


def _matches(provider: str, name: str, target: str) -> bool:
    # The original form suggested bare Claude families like 'opus'. Keep
    # those, but do not match arbitrary fragments of other identifiers.
    family = target.removeprefix("family:")
    if provider == "claude" and family in ("opus", "sonnet", "haiku", "fable"):
        return _family(name.rsplit("/", 1)[-1].removeprefix("claude-"), family)
    if "/" not in target:
        name = name.removeprefix(provider + "/")
    return _family(name, family) if family != target else name == target


def _scheduled(offer: Offer, instant: datetime) -> bool:
    day, hour = instant.isoweekday(), instant.hour
    start, end = offer.start_hour, offer.end_hour
    if start > end and hour < end:  # early hours belong to yesterday's overnight interval
        day = day - 1 or 7
    inside = start <= hour < end if start < end else hour >= start or hour < end
    return (inside and str(day) in offer.weekdays) != offer.offpeak


def _holiday_tiers(cred_id: int | None) -> tuple[str, ...]:
    """Keep the latest pre-cutoff reading's account type through retention.
    A credential or owner-dated period alone doesn't prove prior existence.
    Personal history cannot establish the age of a Team organization."""
    if not cred_id:
        return ()
    key = f"{_PREFIX}proof:{_HOLIDAY}:{_CUTOFF}:{cred_id}"
    with db.tx() as conn:
        saved = conn.execute("SELECT value FROM schema_meta WHERE key=?", (key,)).fetchone()
        family = saved["value"] if saved else ""
        previous = conn.execute("""SELECT plan FROM quota_readings WHERE credential_id=? AND provider='claude'
                                   AND taken_at<? ORDER BY taken_at DESC, id DESC LIMIT 1""", (cred_id, _CUTOFF)).fetchone()
        if previous:
            plan = previous["plan"]
            current = "team" if plan in _TEAM else ""
            if plan in (*_PERSONAL, "max_5x", "max_20x", "free"):
                current = "personal"
            if current != family:
                _store(conn, key, current)
                family = current
    return {"team": _TEAM, "personal": _PERSONAL}.get(family, ())


def gain(rows: list[Offer], provider: str, *, credential_id: int | None = None):
    """Compile and retain account evidence once per build. Only explicitly
    stackable offers multiply the best rate. Check at.uncertain before using
    the numeric rate: an unconfirmed offer may change it."""
    mine = []
    for r in rows:
        if not r.enabled or r.provider != provider or r.credential_id not in (None, credential_id):
            continue
        override = dict(r.overrides).get(credential_id)
        tiers = (r.tier,) if r.tier else None
        if r.builtin == _HOLIDAY:
            tiers = _holiday_tiers(credential_id)
            if override is True:
                tiers = _HOLIDAY_TIERS
        if override is False:
            continue
        names = tuple(m.strip().lower() for m in r.models.split(",") if m.strip())
        mine.append((r, tiers, names))

    def evaluate(model, when, tier, window):
        best = stacked = possible = 1.0
        instant = None
        for r, tiers, names in mine:
            if not r.starts_at <= when < r.ends_at or (r.window and window != r.window):
                continue
            if names and not any(_matches(provider, model.lower(), n) for n in names):
                continue
            if (r.weekdays, r.start_hour, r.end_hour, r.offpeak) != ("1234567", 0, 24, False):
                instant = instant or datetime.fromisoformat(when.replace("Z", "+00:00"))
                if not _scheduled(r, instant):
                    continue
            if r.builtin == _HOLIDAY:
                if window not in ("5h", "7d") and not (window or "").startswith("m:seven_day_"):
                    continue
                if outside_plan(provider, tier, model) or (tier and tier not in _HOLIDAY_TIERS):
                    continue
                if tier not in tiers:
                    possible = max(possible, r.factor)
                    continue
            elif tiers and tier not in tiers:
                continue
            if r.stack:
                stacked *= r.factor
            else:
                best = max(best, r.factor)
        factor = best * stacked
        if not isfinite(factor):
            return 1.0, True
        return factor, possible > best

    def at(model: str, when: str, *, tier: str | None = None, window: str | None = None) -> float:
        return evaluate(model, when, tier, window)[0]

    def uncertain(model: str, when: str, *, tier: str | None = None, window: str | None = None) -> bool:
        return evaluate(model, when, tier, window)[1]

    at.uncertain = uncertain
    return at


def is_peak(provider: str, t: float) -> bool:
    if provider not in PEAK:
        return False
    when = datetime.fromtimestamp(t, timezone.utc)
    return when.weekday() < 5 and when.hour in PEAK[provider][0]


def outside_plan(provider: str, tier: str | None, model: str) -> bool:
    return any(_matches(provider, model.lower(), name) for name in OUTSIDE_PLAN.get((provider, tier), ()))


def model_share(provider: str, tier: str, model: str) -> float:
    return next((share for name, share in MODEL_SHARE.get((provider, tier), {}).items()
                 if _matches(provider, model.lower(), name)), 1.0)


def _check_account(conn, provider: str, credential_id: int | None) -> None:
    if credential_id is not None and (not 0 < credential_id <= db.SQLITE_INT_MAX or not conn.execute(
            "SELECT c.id FROM credentials c JOIN sources s ON s.id=c.source_id WHERE c.id=? AND s.type=?",
            (credential_id, provider)).fetchone()):
        raise ValueError("Choose an account belonging to this provider")


def _store(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO schema_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))


def set_builtin(builtin: str, state: str, credential_id: int | None = None) -> None:
    offer = next((r for r in OFFERS if r.builtin and r.builtin == builtin), None)
    if not offer or state not in ("auto", "on", "off"):
        raise ValueError("Invalid built-in offer setting")
    key = _PREFIX + "builtin:" + builtin
    with db.tx() as conn:
        _check_account(conn, offer.provider, credential_id)
        if credential_id is not None:
            key += f":{credential_id}"
        if state == "auto" or (credential_id is None and state == "on"):
            conn.execute("DELETE FROM schema_meta WHERE key=?", (key,))
        else:
            _store(conn, key, state)


def add(provider: str, label: str, models: str, starts_at: str, ends_at: str, factor: float, *,
        offer_id: int | None = None, credential_id: int | None = None, tier: str = "", window: str = "",
        weekdays: str = "1234567", start_hour: int = 0, end_hour: int = 24, offpeak: bool = False,
        stack: bool = False) -> int:
    """Create or edit an offer and its scope atomically."""
    label, models = label.strip(), models.strip()
    tier, window = tier.strip().lower(), window.strip().lower()
    if not 0 < len(label) <= 80 or not 1 < factor <= 100 or ends_at <= starts_at:
        raise ValueError("Use a name, a factor above 1 up to 100 and an end after the start")
    if len(models) > 255 or (models and not all(re.fullmatch(r"[\w][\w./+:-]*", m.strip().lower().removeprefix("family:"))
                                               for m in models.split(","))):
        raise ValueError("Use comma-separated model IDs or family:prefix")
    if window and not re.fullmatch(r"[a-z0-9_+.:\-]{1,64}", window):
        raise ValueError("Use a window key such as 5h or 7d")
    if (not re.fullmatch("[1-7]{1,7}", weekdays) or len(set(weekdays)) != len(weekdays)
            or not 0 <= start_hour < 24 or not 0 <= end_hour <= 24 or start_hour == end_hour
            or (offpeak and len(weekdays) == 7 and start_hour == 0 and end_hour == 24)):
        raise ValueError("Use weekdays 1–7 once each and a nonempty UTC hour range")
    values = (provider, label, models, starts_at, ends_at, factor)
    scope = dict(credential_id=credential_id, tier=tier, window=window, weekdays=weekdays,
                 start_hour=start_hour, end_hour=end_hour, offpeak=offpeak, stack=stack)
    with db.tx() as conn:
        _check_account(conn, provider, credential_id)
        if tier and not conn.execute("SELECT id FROM sub_plans WHERE provider=? AND tier=?" + db.for_update(conn),
                                     (provider, tier)).fetchone():
            raise ValueError("Choose a tier belonging to this provider")
        if offer_id is None:
            offer_id = conn.execute("""INSERT INTO plan_offers (provider, label, models, starts_at, ends_at, factor)
                                       VALUES (?,?,?,?,?,?)""", values).lastrowid
        else:
            if not 0 < offer_id <= db.SQLITE_INT_MAX or not conn.execute(
                    "SELECT id FROM plan_offers WHERE id=?" + db.for_update(conn), (offer_id,)).fetchone():
                raise ValueError("Unknown offer")
            conn.execute("UPDATE plan_offers SET provider=?, label=?, models=?, starts_at=?, ends_at=?, factor=? WHERE id=?",
                         (*values, offer_id))
        _store(conn, _PREFIX + str(offer_id), json.dumps(scope))
    return offer_id


def uses_tier(conn, provider: str, tier: str) -> bool:
    scopes = conn.execute("""SELECT m.value FROM plan_offers p JOIN schema_meta m ON m.key=CONCAT(?, p.id)
                             WHERE p.provider=?""", (_PREFIX, provider))
    return any(json.loads(r["value"]).get("tier") == tier for r in scopes)


def remove(offer_id: int) -> None:
    with db.tx() as conn:
        conn.execute("DELETE FROM plan_offers WHERE id=?", (offer_id,))
        conn.execute("DELETE FROM schema_meta WHERE key=?", (_PREFIX + str(offer_id),))
