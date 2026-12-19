"""Z.ai's free Start Plan tokens, claimed and spent through Fuse.

Z.ai gives away GLM tokens (a standing daily Start Plan, short weekend
promos) only inside its ZCode app. This module is Fuse's side of that:

- Links: a user signs in to Z.ai through ZCode's sign-in flow
  (sources/zcode.py); the account JWT is kept encrypted in zai_links with
  the last balance read.
- Promos: check() runs every CHECK_INTERVAL. It asks Z.ai what can be
  claimed (the standing offer, in-app promos, and each linked account's
  billing/preview) and keeps the plans in zai_promos.
- Announce: a user with their own Z.ai key gets a notice (a toast on /chat)
  for each active promo they have not claimed; it opens /zai/start, the
  walkthrough (web/zai_start.py): sign in, captcha, claim, how to use.
- Spend: ZaiSource sends a GLM request through the Start Plan first while
  the account has a usable bucket for that model (start_plan_auth), and
  falls back to the user's Coding Plan with a notice when it cannot.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from . import db, notices
from .config import settings
from .crypto import decrypt, encrypt
from .sources import zcode

logger = logging.getLogger(__name__)

CHECK_INTERVAL = 6 * 3600
# A balance read older than this is refreshed before it is shown; routing
# uses an older one and refreshes it in the background.
BALANCE_TTL = 60
ROUTE_BALANCE_TTL = 300
NOTICE_KEY = "zai-promo"
PROVIDER = "zai-start"  # provider_logins row of a sign-in in progress
CLAIM_STATES = ("claimed", "already", "failed")
# Promos announced on /chat/sync are re-read at most this often.
_PROMO_MEMO_TTL = 60

_promo_memo: tuple[float, list[dict]] | None = None
_captcha: tuple[float, dict | None] | None = None
_refreshing: set[int] = set()


def enabled() -> bool:
    return bool(settings.zai_start_enabled)


# ------------------------------------------------------------------ links


def _decode_json(raw, default):
    try:
        value = json.loads(raw) if raw else default
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def link(user_id: int, *, conn=None) -> dict | None:
    """The user's ZCode account: {jwt, zcode_user_id, linked_at, email, expires_at,
    expired, balance, balance_at, claimable, error}; None when not linked."""
    sql, args = "SELECT * FROM zai_links WHERE user_id=?", (int(user_id),)
    row = conn.execute(sql, args).fetchone() if conn is not None else db.fetchone(sql, args)
    if not row:
        return None
    try:
        jwt = decrypt(row["jwt"]) if row["jwt"] else ""
    except Exception:
        jwt = ""
    exp = float(row["jwt_expires_at"]) if row["jwt_expires_at"] is not None else None
    expired = not jwt or (exp is not None and exp - 30 <= time.time())
    return {
        "jwt": "" if expired else jwt,
        "zcode_user_id": row["zcode_user_id"],
        "linked_at": row["linked_at"],
        "email": row["email"] or "",
        "expires_at": exp,
        "expired": expired,
        "balance": _decode_json(row["balance"], {}) or None,
        "balance_at": float(row["balance_at"]) if row["balance_at"] is not None else None,
        "claimable": _decode_json(row["claimable"], []) if row["claimable"] else None,
        "error": row["error"] or "",
    }


def save_link(user_id: int, ready: dict) -> None:
    """Keeps the account a finished sign-in returned (poll_flow ready)."""
    jwt = ready["jwt"]
    with db.tx() as conn:
        old = conn.execute("SELECT zcode_user_id FROM zai_links WHERE user_id=?" + db.for_update(conn),
                           (int(user_id),)).fetchone()
        conn.execute(
            "INSERT INTO zai_links (user_id, zcode_user_id, email, jwt, jwt_expires_at, balance, balance_at, claimable,"
            " linked_at, error) VALUES (?,?,?,?,?,NULL,NULL,NULL,?, '') ON CONFLICT(user_id) DO UPDATE SET"
            " zcode_user_id=excluded.zcode_user_id, email=excluded.email, jwt=excluded.jwt,"
            " jwt_expires_at=excluded.jwt_expires_at, balance=NULL, balance_at=NULL, claimable=NULL,"
            " linked_at=excluded.linked_at, error=''",
            (int(user_id), ready["zcode_user_id"], ready.get("email") or ready.get("name") or "", encrypt(jwt),
             zcode.jwt_expiry(jwt), time.time()),
        )
        if not old or old["zcode_user_id"] != ready["zcode_user_id"]:
            conn.execute("DELETE FROM zai_claims WHERE user_id=?", (int(user_id),))
    _discovered.pop(int(user_id), None)


def unlink(user_id: int) -> None:
    with db.tx() as conn:
        conn.execute("DELETE FROM zai_links WHERE user_id=?", (int(user_id),))
        conn.execute("DELETE FROM zai_claims WHERE user_id=?", (int(user_id),))
    _discovered.pop(int(user_id), None)


def _link_match(user_id: int, acct: dict | None) -> tuple[str, tuple]:
    """A reply from ZCode belongs only to the sign-in that sent the request."""
    if acct is None:
        return "user_id=?", (int(user_id),)
    return "user_id=? AND zcode_user_id=? AND linked_at=?", (int(user_id), acct["zcode_user_id"], acct["linked_at"])


def save_claimable(user_id: int, plans: list[dict], acct: dict | None = None) -> None:
    """The plan ids this account's billing/preview lists now."""
    where, args = _link_match(user_id, acct)
    db.execute("UPDATE zai_links SET claimable=? WHERE " + where, (json.dumps([p["plan_id"] for p in plans]), *args))


def mark_expired(user_id: int, acct: dict | None = None) -> None:
    """Z.ai refused the JWT: the user signs in again (no refresh exists)."""
    where, args = _link_match(user_id, acct)
    db.execute("UPDATE zai_links SET jwt_expires_at=0, error=? WHERE " + where,
               ("Your Z.ai sign-in expired. Sign in again.", *args))


def _save_balance(user_id: int, snapshot: dict, acct: dict | None = None) -> bool:
    where, args = _link_match(user_id, acct)
    with db.tx() as conn:
        saved = conn.execute("UPDATE zai_links SET balance=?, balance_at=?, error='' WHERE " + where,
                             (json.dumps(snapshot), time.time(), *args))
        if not saved.rowcount:
            return False
        _mark_owned_claims(user_id, snapshot, conn=conn)
        return True


async def refresh_balance(user_id: int, *, force: bool = False) -> dict | None:
    """The account's buckets, read again when older than BALANCE_TTL (any age
    with force). None when not linked or the sign-in expired."""
    acct = await asyncio.to_thread(link, user_id)
    if not acct or acct["expired"]:
        return None
    if not force and acct["balance_at"] and time.time() - acct["balance_at"] < BALANCE_TTL:
        return acct["balance"]
    return await _read_balance(user_id, acct)


async def _read_balance(user_id: int, acct: dict, *, allow_cached: bool = True) -> dict | None:
    try:
        snapshot = await zcode.balance(acct["jwt"], int(user_id))
    except zcode.ZCodeError as exc:
        if exc.status == 401:
            await asyncio.to_thread(mark_expired, user_id, acct)
            return None
        logger.info("Z.ai Start Plan balance read failed for user %s: %s", user_id, exc)
        return acct["balance"] if allow_cached else None
    return snapshot if await asyncio.to_thread(_save_balance, user_id, snapshot, acct) else None


def _owns(active: set[str], plan_id: str) -> bool:
    """An active plan is this offer, or a dated issue of it: the standing
    offer zcode-v3-start-plan is granted as zcode-v3-start-plan-0817."""
    return any(have == plan_id or have.startswith(plan_id + "-") for have in active)


def _active_plans(snapshot: dict | None) -> set[str]:
    return {str(p["plan_id"]) for p in (snapshot or {}).get("plans") or []
            if p.get("plan_id") and str(p.get("status") or "active").lower() == "active"}


def _mark_owned_claims(user_id: int, snapshot: dict, *, conn=db) -> None:
    """A plan already active on the account counts as claimed (in ZCode or here)."""
    active = _active_plans(snapshot)
    if not active:
        return
    known = [p["plan_id"] for p in conn.execute("SELECT plan_id FROM zai_promos").fetchall()]
    for plan_id in sorted(active | {k for k in known if _owns(active, k)}):
        if not conn.execute("SELECT 1 FROM zai_claims WHERE user_id=? AND plan_id=? AND status IN ('claimed','already')",
                            (int(user_id), plan_id)).fetchone():
            _record(user_id, plan_id, "already", conn=conn)


def start_plan_auth(user_id: int | None, model: str) -> tuple[str, dict] | None:
    """(JWT, bucket) when this user's Start Plan can serve `model` now, from
    the last balance read; an old read is refreshed in the background."""
    if not user_id or not enabled():
        return None
    acct = link(user_id)
    if not acct or acct["expired"]:
        return None
    if not acct["balance_at"] or time.time() - acct["balance_at"] > ROUTE_BALANCE_TTL:
        _refresh_later(int(user_id))
    bucket = zcode.bucket_for(acct["balance"], model)
    return (acct["jwt"], bucket) if bucket else None


def _refresh_later(user_id: int) -> None:
    if user_id in _refreshing:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _refreshing.add(user_id)

    async def run():
        try:
            await refresh_balance(user_id, force=True)
        except Exception:
            logger.warning("Z.ai Start Plan background balance refresh failed", exc_info=True)
        finally:
            _refreshing.discard(user_id)

    loop.create_task(run())


_used_at: dict[int, float] = {}


def note_used(user_id: int) -> None:
    """A request the Start Plan served: its balance is read again soon (at
    most once a BALANCE_TTL), so the meter follows."""
    now = time.time()
    if now - _used_at.get(int(user_id), 0) < BALANCE_TTL:
        return
    _used_at[int(user_id)] = now
    _refresh_later(int(user_id))


def note_spent(user_id: int) -> None:
    """The Start Plan refused a request (quota spent, expired): the next
    request skips it until a fresh balance read says otherwise."""
    db.execute("UPDATE zai_links SET balance_at=NULL, balance=? WHERE user_id=?",
               (json.dumps({"plans": [], "buckets": []}), int(user_id)))
    _refresh_later(int(user_id))


# ------------------------------------------------------------------ promos


def _promo_row(row) -> dict:
    return {"plan_id": row["plan_id"], "name": row["name"] or row["plan_id"], "description": row["description"] or "",
            "entitlements": _decode_json(row["entitlements"], []), "source": row["source"] or "",
            "priority": int(row["priority"] or 0), "first_seen": float(row["first_seen"]),
            "last_seen": float(row["last_seen"]), "active": bool(row["active"])}


def promos(*, active_only: bool = True) -> list[dict]:
    sql = "SELECT * FROM zai_promos" + (" WHERE active=1" if active_only else "") + " ORDER BY priority DESC, first_seen DESC"
    return [_promo_row(r) for r in db.fetchall(sql)]


def _active_promos() -> list[dict]:
    global _promo_memo
    if _promo_memo and time.time() - _promo_memo[0] < _PROMO_MEMO_TTL:
        return _promo_memo[1]
    found = promos()
    _promo_memo = (time.time(), found)
    return found


def _upsert_promo(plan: dict, now: float) -> bool:
    """Saves a plan seen now. True when it is new or came back (a new batch):
    failed claims of an earlier batch may try again."""
    old = db.fetchone("SELECT * FROM zai_promos WHERE plan_id=?", (plan["plan_id"],))
    ents = plan.get("entitlements") or []
    if old:
        keep = _decode_json(old["entitlements"], [])
        name = plan["name"] if plan.get("name") and plan["name"] != plan["plan_id"] else old["name"]
        db.execute("UPDATE zai_promos SET name=?, description=?, entitlements=?, source=?, priority=?, last_seen=?, active=1"
                   " WHERE plan_id=?",
                   (name, plan.get("description") or old["description"], json.dumps(ents or keep),
                    plan.get("source") or old["source"], int(plan.get("priority") or old["priority"] or 0), now,
                    plan["plan_id"]))
        return not old["active"]
    db.execute("INSERT INTO zai_promos (plan_id, name, description, entitlements, source, priority, first_seen, last_seen,"
               " active) VALUES (?,?,?,?,?,?,?,?,1)",
               (plan["plan_id"], plan.get("name") or plan["plan_id"], plan.get("description") or "", json.dumps(ents),
                plan.get("source") or "", int(plan.get("priority") or 0), now, now))
    return True


def _captcha_cached() -> dict | None:
    return _captcha[1] if _captcha else None


async def captcha_config() -> dict | None:
    """The captcha scene for a claim, from ZCode's remote config (cached a check)."""
    global _captcha
    if _captcha and time.time() - _captcha[0] < CHECK_INTERVAL and _captcha[1]:
        return _captcha[1]
    try:
        configs = await zcode.client_configs()
    except zcode.ZCodeError:
        return _captcha_cached()
    _captcha = (time.time(), zcode.captcha_config(configs))
    return _captcha[1]


_discovered: dict[int, float] = {}
DISCOVER_TTL = 600


async def discover(user_id: int, *, force: bool = False) -> None:
    """Asks Z.ai what this account can claim now (its billing/preview and
    in-app promos) and keeps the plans, at most every DISCOVER_TTL: on
    sign-in and when the walkthrough opens, so a promo does not wait for
    the 6-hour check."""
    global _promo_memo
    now = time.time()
    if not force and now - _discovered.get(int(user_id), 0) < DISCOVER_TTL:
        return
    _discovered[int(user_id)] = now
    acct = await asyncio.to_thread(link, user_id)
    if not acct or acct["expired"]:
        return
    found: dict[str, dict] = {}
    try:
        plans = await zcode.claimable(acct["jwt"], int(user_id))
        await asyncio.to_thread(save_claimable, user_id, plans, acct)
        found.update((p["plan_id"], p) for p in plans)
    except zcode.ZCodeError as exc:
        if exc.status == 401:
            await asyncio.to_thread(mark_expired, user_id, acct)
            return
    try:
        for plan in await zcode.campaigns(acct["jwt"], int(user_id)):
            found.setdefault(plan["plan_id"], plan)
    except zcode.ZCodeError:
        pass
    for plan in found.values():
        if await asyncio.to_thread(_upsert_promo, plan, now):
            await asyncio.to_thread(db.execute, "DELETE FROM zai_claims WHERE plan_id=? AND status='failed'",
                                    (plan["plan_id"],))
    if found:
        _promo_memo = None


async def check() -> dict:
    """The background check: what Z.ai lets accounts claim right now. Any
    linked account's billing/preview is the authoritative list; the standing
    offer and in-app promos are read without one. Promos no source names any
    more go inactive, but only when at least one source answered."""
    global _promo_memo, _captcha
    if not enabled():
        return {"skipped": True}
    started = time.time()
    await zcode.refresh_version()
    seen: dict[str, dict] = {}
    answered = 0
    try:
        configs = await zcode.client_configs()
        _captcha = (time.time(), zcode.captcha_config(configs))
        offer = zcode.standing_offer(configs)
        if offer:
            seen[offer["plan_id"]] = offer
        answered += 1
    except zcode.ZCodeError as exc:
        logger.info("Z.ai client config read failed: %s", exc)
    try:
        for plan in await zcode.campaigns():
            seen.setdefault(plan["plan_id"], plan)
        answered += 1
    except zcode.ZCodeError as exc:
        logger.info("Z.ai promo read failed: %s", exc)
    rows = await asyncio.to_thread(db.fetchall, "SELECT user_id FROM zai_links")
    gate = asyncio.Semaphore(4)

    async def per_user(user_id: int) -> int:
        async with gate:
            acct = await asyncio.to_thread(link, user_id)
            if not acct or acct["expired"]:
                return 0
            try:
                plans = await zcode.claimable(acct["jwt"], user_id)
            except zcode.ZCodeError as exc:
                if exc.status == 401:
                    await asyncio.to_thread(mark_expired, user_id, acct)
                return 0
            for plan in plans:
                # A preview names the plan with its grants: it wins over a bare id.
                if plan["plan_id"] not in seen or not seen[plan["plan_id"]].get("entitlements"):
                    seen[plan["plan_id"]] = plan
            await asyncio.to_thread(save_claimable, user_id, plans, acct)
            await refresh_balance(user_id, force=True)
            return 1

    answered += sum(await asyncio.gather(*(per_user(int(r["user_id"])) for r in rows)))
    if answered:
        for plan in seen.values():
            if await asyncio.to_thread(_upsert_promo, plan, started):
                await asyncio.to_thread(db.execute, "DELETE FROM zai_claims WHERE plan_id=? AND status='failed'",
                                        (plan["plan_id"],))
        await asyncio.to_thread(db.execute, "UPDATE zai_promos SET active=0 WHERE last_seen < ?", (started,))
    _promo_memo = None
    users = await asyncio.to_thread(_own_key_users)
    for user_id in users:
        await asyncio.to_thread(announce, user_id)
    return {"promos": len(seen), "answered": answered, "users": len(users)}


async def loop() -> None:
    """Runs check() at boot (after a minute) and every CHECK_INTERVAL."""
    await asyncio.sleep(60)
    while True:
        try:
            result = await check()
            logger.info("Z.ai promo check: %s", result)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("Z.ai promo check failed", exc_info=True)
        await asyncio.sleep(CHECK_INTERVAL)


# --------------------------------------------------------------- announce


def own_key(user_id: int) -> bool:
    from .sources.zai import zai_own_access

    try:
        return bool(zai_own_access(int(user_id))["ok"])
    except Exception:
        return False


def _own_key_users() -> list[int]:
    from .sources.zai import ensure_zai_source

    rows = db.fetchall("SELECT DISTINCT donated_by FROM credentials WHERE source_id=? AND disabled=0 AND donated_by IS NOT NULL",
                       (ensure_zai_source(),))
    return [int(r["donated_by"]) for r in rows if own_key(int(r["donated_by"]))]


def claims(user_id: int, *, conn=None) -> dict[str, dict]:
    sql, args = "SELECT plan_id, status, message, created_at FROM zai_claims WHERE user_id=?", (int(user_id),)
    rows = conn.execute(sql, args).fetchall() if conn is not None else db.fetchall(sql, args)
    return {r["plan_id"]: {"status": r["status"], "message": r["message"] or "", "at": float(r["created_at"])} for r in rows}


def open_promos(user_id: int) -> list[dict]:
    """Active promos this user has not claimed (nor failed in this batch).
    A linked account whose preview no longer lists a plan cannot claim it."""
    active = _active_promos()
    return _account_promos(user_id, active)[2] if active else []


def _account_promos(user_id: int, active: list[dict]) -> tuple[dict | None, dict, list[dict]]:
    # A relink must not pair the new account with the previous account's claims.
    with db.tx() as conn:
        acct = link(user_id, conn=conn)
        done = claims(user_id, conn=conn)
    listed = set(acct["claimable"]) if acct and not acct["expired"] and acct["claimable"] is not None else None
    out = []
    for promo in active:
        if promo["plan_id"] in done:
            continue
        if listed is not None and promo["source"] == "preview" and promo["plan_id"] not in listed:
            continue
        out.append(promo)
    return acct, done, out


def _tokens(n: int) -> str:
    for size, unit in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "K")):
        if n >= size:
            value = n / size
            return f"{value:.0f}{unit}" if value >= 10 or value == int(value) else f"{value:.1f}{unit}"
    return str(n)


def summary(promo: dict) -> str:
    """'100M GLM-5.4 tokens' or '3M GLM-5.3 + 5M GLM-5.3-Flash tokens a day'."""
    ents = promo.get("entitlements") or []
    if not ents:
        return "Free GLM tokens"
    parts = " + ".join(f"{_tokens(e['tokens'])} {e['model']}" for e in ents[:3])
    daily = all(str(e.get("period") or "").lower() == "daily" for e in ents)
    return f"{parts} tokens" + (" a day" if daily else "")


def announce(user_id: int) -> None:
    """Posts (once per plan) the notice offering this user's open promos.
    Only for users with their own Z.ai key; never raises."""
    try:
        if not enabled() or not _active_promos() or not own_key(user_id):
            return
        for promo in open_promos(user_id):
            notices.try_post(
                user_id, NOTICE_KEY, kind="ok",
                title="Free Z.ai tokens",
                body=f"{promo['name']}: {summary(promo)}, free from Z.ai. Claim them with your Z.ai account in about a minute.",
                item=promo["plan_id"],
                url=f"/zai/start?plan={promo['plan_id']}",
            )
    except Exception:
        logger.warning("Z.ai promo notice for user %s failed", user_id, exc_info=True)


# ------------------------------------------------------------------- claim


def _record(user_id: int, plan_id: str, status: str, message: str = "", *, conn=db) -> None:
    conn.execute("INSERT INTO zai_claims (user_id, plan_id, status, message, created_at) VALUES (?,?,?,?,?)"
                 " ON CONFLICT(user_id, plan_id) DO UPDATE SET status=excluded.status, message=excluded.message,"
                 " created_at=excluded.created_at", (int(user_id), plan_id, status, message[:500], time.time()))


def _record_result(user_id: int, acct: dict, plan_id: str, status: str, message: str) -> bool:
    where, args = _link_match(user_id, acct)
    with db.tx() as conn:
        if not conn.execute("SELECT 1 FROM zai_links WHERE " + where + db.for_update(conn), args).fetchone():
            return False
        _record(user_id, plan_id, status, message, conn=conn)
        return True


def _already(exc: zcode.ZCodeError) -> bool:
    return str(exc.code) == "1003" or "already" in str(exc).lower()


async def claim(user_id: int, plan_id: str, captcha_param: str, *, linked_at: float | None = None) -> dict:
    """Claims plan_id for the user's account with a captcha proof. Returns
    {ok, status, message, plan?, balance?}; status names what to show:
    claimed, already, failed, retry, signin (sign in again) or captcha (solve again)."""
    acct = await asyncio.to_thread(link, user_id)
    if not acct or acct["expired"]:
        return {"ok": False, "status": "signin", "message": "Sign in to Z.ai first."}
    changed = {"ok": False, "status": "signin", "message": "Your linked Z.ai account changed. Check the account again."}
    if linked_at is not None and linked_at != acct["linked_at"]:
        return changed
    cap = await captcha_config()
    status, message = "claimed", ""
    plan = balance = None
    try:
        plan = await zcode.claim(acct["jwt"], int(user_id), plan_id, captcha_param, (cap or {}).get("region", ""))
    except zcode.ZCodeError as exc:
        if exc.status == 401:
            await asyncio.to_thread(mark_expired, user_id, acct)
            return {"ok": False, "status": "signin", "message": "Your Z.ai sign-in expired. Sign in again."}
        if exc.retryable_claim():
            # The POST may have worked. Check a fresh balance, never replay a one-use proof.
            balance = await _read_balance(user_id, acct, allow_cached=False)
            if not _owns(_active_plans(balance), plan_id):
                return {"ok": False, "status": "retry", "message": "Z.ai did not confirm the claim. Try again."}
        elif str(exc.code) == "3007" or "verification" in str(exc).lower():
            return {"ok": False, "status": "captcha", "message": str(exc) or "The security check failed. Try again."}
        else:
            status, message = ("already" if _already(exc) else "failed"), str(exc)
    if not await asyncio.to_thread(_record_result, user_id, acct, plan_id, status, message):
        return changed
    result = {"ok": status != "failed", "status": status, "message": message}
    if plan is not None:
        result["plan"] = plan
    if result["ok"]:
        result["balance"] = balance if balance is not None else await _read_balance(user_id, acct)
    await asyncio.to_thread(_settle_notice, user_id)
    return result


def _settle_notice(user_id: int) -> None:
    """Closes the promo notice once nothing is left to claim."""
    if not open_promos(user_id):
        notices.dismiss_key(user_id, NOTICE_KEY)


# ------------------------------------------------------------------- page


def _public_balance(snapshot: dict | None) -> dict | None:
    if not snapshot:
        return None
    now = time.time()
    return {"plans": snapshot.get("plans") or [],
            "buckets": [{**b, "usable": zcode.usable(b, now)} for b in snapshot.get("buckets") or []]}


async def state(user_id: int) -> dict:
    """What the walkthrough page shows."""
    acct = await asyncio.to_thread(link, user_id)
    if acct and not acct["expired"]:
        await discover(user_id)
        await refresh_balance(user_id)
    listed = await asyncio.to_thread(promos)
    acct, done, opened = await asyncio.to_thread(_account_promos, user_id, listed)
    open_ids = {p["plan_id"] for p in opened}
    balance = acct["balance"] if acct and not acct["expired"] else None
    return {
        "enabled": enabled(),
        "own_key": await asyncio.to_thread(own_key, user_id),
        "linked": {"email": acct["email"], "expired": acct["expired"], "expires_at": acct["expires_at"],
                   "linked_at": acct["linked_at"], "error": acct["error"]} if acct else None,
        "promos": [{"plan_id": p["plan_id"], "name": p["name"], "description": p["description"],
                    "summary": summary(p), "entitlements": p["entitlements"], "open": p["plan_id"] in open_ids,
                    "claim": done.get(p["plan_id"])} for p in listed],
        "captcha": await captcha_config(),
        "balance": _public_balance(balance),
        "checked_at": max((p["last_seen"] for p in listed), default=None),
    }
