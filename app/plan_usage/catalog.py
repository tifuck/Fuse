"""Subscription plans and what each account pays.

`sub_plans` is the catalog: one row per provider tier with its monthly list
price (in its currency, with a USD rate), the plan names providers report
for it (aliases) and its published limits, whose ratios the Plans page sets
beside the measured ones. Seeded prices were checked against the providers'
pricing pages on 2026-12-12; an admin edits them on /admin/pricing.

`credential_plans` is each account's plan over time: a row per plan period,
opened when a reading reports a new plan name (capture), closed when the
next one starts. Its owner (or an admin) picks the tier when the name is
ambiguous, sets what they really pay and over how many months, and can say
the account is used only through Fuse.
"""

from __future__ import annotations

import json

from .. import db
from . import rules
from .windows import num, same_plan

# Monthly list prices in USD, checked against the providers' pricing pages
# on 2026-12-14 (US prices, billed monthly). Cursor's plans (now legacy Grok
# Build plans) and SuperGrok Lite/SuperGrok/Heavy keep their price. Team
# plans are per seat; a provider that reports one name for every seat type
# matches the standard seat, and a premium seat is the owner's pick.
# published: each tier's stated allowance per window, in any one unit per
# provider. Compare uses ratios; RouterPlus states the allowance in USD.
SEED = (
    ("zai", "lite", "Lite", ["lite"], 18, {"5h": 2000, "7d": 10000}),
    ("zai", "pro", "Pro", ["pro"], 80, {"5h": 12000, "7d": 60000}),
    ("zai", "max", "Max", ["max"], 168, {"5h": 28000, "7d": 140000}),
    ("claude", "pro", "Pro", ["pro"], 20, {"5h": 1, "7d": 1}),
    ("claude", "max", "Max", ["max", "max_5x"], 100, {"5h": 5, "7d": 5}),
    ("claude", "ultra", "Ultra (Max 20x)", ["max_20x", "ultra"], 200, {"7d": 10}),
    ("claude", "team", "Team", ["team"], 25, {}),
    ("claude", "team_premium", "Team Premium seat", [], 125, {}),
    # Go's price loads client-side on chatgpt.com: $8 is its US launch price.
    ("chatgpt", "go", "Go", ["go"], 8, {}),
    ("chatgpt", "plus", "Plus", ["plus"], 20, {}),
    # Codex maps these wire names to Pro 100, 200 and 500 in its status display.
    ("chatgpt", "pro_100", "Pro 100", ["prolite"], 100, {}),
    ("chatgpt", "pro_200", "Pro 200", ["pro"], 200, {}),
    ("chatgpt", "pro_500", "Pro 500", ["promax"], 500, {}),
    # Codex reports both Business seat types as "team".
    ("chatgpt", "business", "Business", ["team", "business"], 25, {}),
    ("chatgpt", "business_premium", "Business Premium seat", [], 125, {}),
    ("kimi", "plus", "Plus", ["plus"], 19, {}),
    ("kimi", "pro", "Pro", ["pro"], 39, {}),
    ("kimi", "max", "Max", ["max"], 99, {}),
    ("kimi", "ultra", "Ultra", ["ultra"], 199, {}),
    ("cursor", "pro", "Pro", ["pro"], 20, {}),
    ("cursor", "pro_plus", "Pro+", ["pro+", "pro_plus", "pro plus"], 60, {}),
    ("cursor", "ultra", "Ultra", ["ultra"], 200, {}),
    # Start is India-only at INR 649 a month, here at about 90 INR per USD.
    ("cursor", "start", "Start", ["start"], 7.2, {}),
    ("cursor", "teams", "Teams", ["teams", "team"], 40, {}),
    ("cursor", "teams_premium", "Teams Premium seat", [], 120, {}),
    # OpenCode Go's usage reply names no plan: its accounts start on Go (BASE_TIER).
    ("opencode_go", "go", "Go", [], 10, {}),
    ("opencode_go", "go_plus", "Go Plus", [], 40, {}),
    ("opencode_go", "go_teams", "Go Teams (per member)", [], 20, {}),
    # Ollama Cloud's names come from its monthly credit allowance
    # (keyed._OLLAMA_PLANS); MiMo's catalog probe reports only "token plan",
    # so its accounts start on Lite (BASE_TIER).
    ("ollama", "pro", "Pro", ["pro"], 20, {}),
    ("ollama", "max", "Max", ["max"], 100, {}),
    ("ollama", "team", "Team", ["team"], 500, {}),
    ("mimo", "lite", "Lite", [], 6, {}),
    ("mimo", "standard", "Standard", [], 16, {}),
    ("mimo", "pro", "Pro", [], 50, {}),
    ("mimo", "max", "Max", [], 100, {}),
    # NanoGPT reports an active plan only as "subscription".
    ("nanogpt", "pro", "Pro", ["subscription"], 12, {}),
    # https://app.routerplus.com/docs/pricing.md — Pass covers DeepSeek
    # V4.1 Flash 1214 only. The monthly allowance is not a meter reading.
    ("routerplus", "pass", "Pass", [], 5, {"30d": 125}),
    ("routerplus", "pass_plus", "Pass Plus", [], 10, {"30d": 260}),
    ("routerplus", "pass_max", "Pass Max", [], 50, {"30d": 1500}),
    # Lyber's plans are monthly usage credit, named by their requests per
    # minute (lyber.PLANS); published is each plan's credit in USD.
    ("lyber", "starter", "Starter", [], 15, {"30d": 20}),
    ("lyber", "pro", "Pro", [], 45, {"30d": 60}),
    ("lyber", "max", "Max", [], 180, {"30d": 250}),
    ("lyber", "founder", "Founder", [], 1000, {"30d": 1500}),
    ("devin", "pro", "Pro", ["pro"], 20, {}),
    ("devin", "max", "Max", ["max"], 200, {}),
    ("devin", "teams", "Teams", ["teams"], 80, {}),
    # Antigravity is matched on Google's tier id (paidTier.id; agy 1.5.21 knows
    # G1_PLUS, G1_PRO, G1_ULTRA_LITE and G1_ULTRA): both Ultra tiers are named
    # "Google AI Ultra". Ultra Lite is the 5x ($99.99) tier: an account upgraded
    # from Pro to Ultra 5x reports g1-ultra-lite-tier (agy 1.5.27, 2026-12-09);
    # g1-ultra-tier is then the 20x one.
    ("antigravity", "plus", "Google AI Plus", ["g1-plus-tier"], 4.99, {}),
    ("antigravity", "pro", "Google AI Pro", ["g1-pro-tier", "google ai pro"], 19.99, {}),
    ("antigravity", "ultra_5x", "Google AI Ultra 5x", ["g1-ultra-lite-tier"], 99.99, {}),
    ("antigravity", "ultra_20x", "Google AI Ultra 20x", ["g1-ultra-tier"], 199.99, {}),
    # x.ai reports its CLI tier display name (subscription_tier_display): both
    # current (Super/Ultra) and legacy SuperGrok names are aliased.
    ("grok", "plus", "Plus", ["plus"], 8, {}),
    ("grok", "lite", "SuperGrok Lite", ["supergrok lite", "lite"], 10, {}),
    ("grok", "supergrok", "SuperGrok", ["supergrok", "premium"], 30, {}),
    ("grok", "super", "Super", ["super", "supergrok plus"], 100, {}),
    ("grok", "ultra", "Ultra", ["ultra", "supergrok ultra"], 200, {}),
    ("grok", "heavy", "SuperGrok Heavy", ["supergrok heavy", "heavy"], 300, {}),
)


# Providers whose readings never name a tier: an account the catalog cannot
# match is priced at the base tier until its owner picks another.
BASE_TIER = {"opencode_go": "go", "mimo": "lite"}


def ensure_seed() -> None:
    """Add the seeded tiers a database lacks and bring rows still as seeded
    (origin 'seed') up to SEED; rows an admin saved are never touched."""
    now = db.now()
    with db.tx() as conn:
        have = {(r["provider"], r["tier"]): r for r in conn.execute(
            "SELECT id, provider, tier, label, aliases, price_micros, published, confirmed, origin FROM sub_plans").fetchall()}
        for provider, tier, label, aliases, usd, published in SEED:
            values = (label, json.dumps(aliases), round(usd * 1_000_000), json.dumps(published), 1)
            row = have.get((provider, tier))
            if row is None:
                conn.execute(
                    """INSERT INTO sub_plans (provider, tier, label, aliases, price_micros, published, confirmed, origin,
                       updated_at) VALUES (?,?,?,?,?,?,?,?,?)""",
                    (provider, tier, *values, "seed", now),
                )
            elif row["origin"] == "seed" and (row["label"], row["aliases"], int(row["price_micros"]), row["published"],
                                              int(row["confirmed"])) != values:
                conn.execute("UPDATE sub_plans SET label=?, aliases=?, price_micros=?, published=?, confirmed=?, updated_at=? WHERE id=?",
                             (*values, now, row["id"]))


def aliases(row) -> list[str]:
    try:
        names = json.loads(row["aliases"] or "[]")
    except ValueError:
        return []
    return [str(n).strip().lower() for n in names if str(n).strip()] if isinstance(names, list) else []


def published(row) -> dict:
    try:
        data = json.loads(row["published"] or "{}")
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: n for k, v in data.items() if isinstance(v, (int, float)) and (n := num(v)) is not None and n > 0}


def match(conn, provider: str, detected: str) -> int | None:
    """The catalog tier a reported plan name maps to (else the provider's
    BASE_TIER), or None."""
    rows = conn.execute("SELECT id, tier, aliases FROM sub_plans WHERE provider=?", (provider,)).fetchall()
    if detected:
        matches = []
        for row in rows:
            if detected == row["tier"]:
                return int(row["id"])
            if detected in aliases(row):
                matches.append(int(row["id"]))
        # An alias shared by two tiers needs an owner choice, not the first row.
        if matches:
            return matches[0] if len(matches) == 1 else None
    return next((int(row["id"]) for row in rows if row["tier"] == BASE_TIER.get(provider)), None)


def _open(conn, cred_id: int):
    return conn.execute(
        "SELECT * FROM credential_plans WHERE credential_id=? AND ended_at IS NULL ORDER BY id DESC LIMIT 1" + db.for_update(conn),
        (cred_id,),
    ).fetchone()


def note_plan(conn, cred_id: int, provider: str, detected: str, now: str) -> None:
    """Keep the account's plan period current with a reading's plan name."""
    reading_plan(conn, cred_id, provider, detected, now)


def reading_plan(conn, cred_id: int, provider: str, detected: str, now: str) -> str:
    """Update the period and return the most precise known name for this read."""
    current = _open(conn, cred_id)
    if current is not None:
        previous = current["detected"]
        # Missing profile details are not a downgrade from Max 20x to Max 5x.
        if (not detected or (provider == "mimo" and previous and detected == "token plan")
                or (previous and detected == "max" and same_plan(previous, detected))):
            detected = previous
        if previous == detected and (current["confirmed"] or current["plan_id"] is not None):
            return detected
    plan_id = match(conn, provider, detected)
    if current is not None and (same_plan(previous, detected) or (plan_id is not None and plan_id == current["plan_id"])):
        # First detection, a finer name, or another name of the same tier:
        # keep owner settings and follow the catalog unless explicitly picked.
        if current["confirmed"]:
            plan_id = current["plan_id"]
        if previous != detected or plan_id != current["plan_id"]:
            conn.execute("UPDATE credential_plans SET detected=?, plan_id=? WHERE id=?", (detected, plan_id, current["id"]))
            if plan_id != current["plan_id"]:
                conn.execute("UPDATE quota_cycles SET plan_id=? WHERE credential_id=? AND end_at>=?",
                             (plan_id, cred_id, current["started_at"]))
                # A finer detection can change which offers or paid extras
                # applied. Capture holds the credential lock: rebuild later.
                from .cycles import queue_rebuild
                queue_rebuild(conn, cred_id)
        return detected
    if current is not None:
        conn.execute("UPDATE credential_plans SET ended_at=? WHERE id=?", (now, current["id"]))
    conn.execute(
        """INSERT INTO credential_plans (credential_id, plan_id, detected, fuse_only, started_at)
           VALUES (?,?,?,?,?)""",
        (cred_id, plan_id, detected, int(current["fuse_only"]) if current is not None else 0, now),
    )
    return detected


def set_account(cred_id: int, *, plan_id: int | None, price_micros: int | None, period_months: int | None,
                fuse_only: bool, changed_at: str | None = None) -> None:
    """The owner's settings for the account's current plan period. plan_id
    None goes back to the tier its plan name maps to. changed_at, after the
    period began, ends it there and starts a new one with these settings: an
    upgrade or downgrade the provider's reads do not name. The old period
    and its cycles keep their tier."""
    with db.tx() as conn:
        current = _open(conn, cred_id)
        if current is None:
            conn.execute("INSERT INTO credential_plans (credential_id, detected, started_at) VALUES (?,?,?)",
                         (cred_id, "", db.now()))
            current = _open(conn, cred_id)
        if changed_at:
            if changed_at <= current["started_at"]:
                raise ValueError(f"The current plan began {current['started_at'][:10]}: pick a later day.")
            conn.execute("UPDATE credential_plans SET ended_at=? WHERE id=?", (changed_at, current["id"]))
            conn.execute("INSERT INTO credential_plans (credential_id, plan_id, detected, started_at) VALUES (?,?,?,?)",
                         (cred_id, current["plan_id"], current["detected"], changed_at))
            current = _open(conn, cred_id)
        if plan_id is None:
            provider = conn.execute("SELECT s.type FROM credentials c JOIN sources s ON s.id=c.source_id WHERE c.id=?",
                                    (cred_id,)).fetchone()
            if provider and provider["type"] == "routerplus":
                price_micros = None  # Pay as you go has no subscription fee.
            else:
                plan_id = match(conn, provider["type"] if provider else "", current["detected"])
            confirmed = 0
        else:
            confirmed = 1
        conn.execute(
            """UPDATE credential_plans SET plan_id=?, confirmed=?, price_micros=?, period_months=?, fuse_only=?
               WHERE id=?""",
            (plan_id, confirmed, price_micros, period_months if price_micros is not None else None,
             1 if fuse_only else 0, current["id"]),
        )
        if current["plan_id"] != plan_id:
            # An owner correction applies to the current period immediately,
            # including cycles older than the incremental rebuild horizon.
            conn.execute("UPDATE quota_cycles SET plan_id=? WHERE credential_id=? AND end_at>=?",
                         (plan_id, cred_id, current["started_at"]))
    if changed_at or current["plan_id"] != plan_id:
        # Re-evaluate tier-specific offers and exclusions after releasing the lock.
        from . import cycles
        cycles.build(cred_id, full=True)


def set_period_price(cred_id: int, period_id: int, price_micros: int | None, months: int) -> bool:
    """Correct just the amount paid, including for a plan no longer held."""
    with db.tx() as conn:
        row = conn.execute("SELECT id FROM credential_plans WHERE credential_id=? AND id=?" + db.for_update(conn),
                           (cred_id, period_id)).fetchone()
        if not row:
            return False
        conn.execute("UPDATE credential_plans SET price_micros=?, period_months=? WHERE id=? AND credential_id=?",
                     (price_micros, months if price_micros is not None else None, period_id, cred_id))
    return True


def monthly_cost(account_plan, plan) -> int | None:
    """What the account costs a month, USD micros: the owner's price over its
    period, else the tier's list price. None when neither is known."""
    if account_plan is not None and account_plan["price_micros"] is not None:
        return int(account_plan["price_micros"]) // max(1, int(account_plan["period_months"] or 1))
    if plan is not None and plan["price_micros"]:
        return int(int(plan["price_micros"]) * float(plan["usd_rate"] or 1))
    return None


def _check_identity(conn, plan_id: int, identity: tuple[str, str] | None = None) -> None:
    row = conn.execute("SELECT provider, tier FROM sub_plans WHERE id=?" + db.for_update(conn), (plan_id,)).fetchone()
    if not row:
        raise ValueError("Unknown plan")
    if identity == (row["provider"], row["tier"]):
        return
    if (conn.execute("SELECT 1 FROM credential_plans WHERE plan_id=? LIMIT 1", (plan_id,)).fetchone()
            or conn.execute("SELECT 1 FROM quota_cycles WHERE plan_id=? LIMIT 1", (plan_id,)).fetchone()
            or rules.uses_tier(conn, row["provider"], row["tier"])):
        raise ValueError("This plan is in use. Keep its provider and tier to preserve account history.")


def save_plan(*, plan_id: int | None, provider: str, tier: str, label: str, alias_list: list[str],
              price_micros: int, currency: str, usd_rate: float, published_json: dict, confirmed: bool) -> None:
    now = db.now()
    values = (provider, tier, label, json.dumps(alias_list), price_micros, currency, usd_rate,
              json.dumps(published_json), 1 if confirmed else 0, now)
    with db.tx() as conn:
        if plan_id:
            _check_identity(conn, plan_id, (provider, tier))
            conn.execute(
                """UPDATE sub_plans SET provider=?, tier=?, label=?, aliases=?, price_micros=?, currency=?, usd_rate=?,
                   published=?, confirmed=?, updated_at=?, origin='manual' WHERE id=?""",
                (*values, plan_id),
            )
        else:
            conn.execute(
                """INSERT INTO sub_plans (provider, tier, label, aliases, price_micros, currency, usd_rate, published,
                   confirmed, updated_at, origin) VALUES (?,?,?,?,?,?,?,?,?,?,'manual')""",
                values,
            )


def delete_plan(plan_id: int) -> None:
    with db.tx() as conn:
        _check_identity(conn, plan_id)
        conn.execute("DELETE FROM sub_plans WHERE id=?", (plan_id,))


def admin_rows() -> list[dict]:
    """The catalog as /admin/pricing edits it."""
    return [{"id": int(p["id"]), "provider": p["provider"], "tier": p["tier"], "label": p["label"],
             "aliases": ", ".join(aliases(p)), "price": f"{int(p['price_micros']) / 1e6:g}", "currency": p["currency"],
             "usd_rate": f"{float(p['usd_rate']):g}", "confirmed": bool(p["confirmed"]), "origin": p["origin"],
             "published": ", ".join(f"{k}={v:g}" for k, v in published(p).items())} for p in plans()]


def plans() -> list:
    return db.fetchall("SELECT * FROM sub_plans ORDER BY provider, price_micros, id")
