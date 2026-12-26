"""Admin and per-user policy for donated Grok, ChatGPT, Z.AI, Devin, Kimi, Xiaomi, Claude, Cursor, NanoGPT and Refuseless pools.

Three admin switches per pool, stored on sources.config:

* pool_shared (default True): accounts may be shared across users. When
  False, every user is routed only onto accounts they linked and nobody's
  accounts are shared.
* open_access (default False): any registered user may use the pool without
  linking an account of their own. They reach only accounts shared with
  everyone.
* allow_platform (default True): owners may share with everyone on Fuse.
  When False, "platform" sharing reads as "everyone".

Two settings per user and pool, stored on users.pool_prefs, while the admin
has sharing on:

* share: who else may be routed onto this user's accounts.
  - "platform": every signed-in user, even one with no account of their own
    and no open access. Such a user is admitted to the pool onto these
    accounts (and "picked" ones naming them) only.
  - "everyone": anyone with access to the pool: their own live account, the
    admin's open access or (Z.AI) a shared x.ai/OpenAI account. The default,
    except in pay-as-you-go pools listed in DEFAULT_SHARE.
  - "contributors": only users who share a live account in this pool too,
    at "contributors" or wider (LENDING_LEVELS).
  - "picked": only the users listed in picked, who are admitted like
    "platform" ones.
  - "private": nobody. A private donor also uses only their own accounts,
    so keeping accounts back never buys a seat on everyone else's.
* use: which accounts this user's requests go to.
  - "pool": their own accounts first, then the accounts shared with them
    when theirs are busy, at capacity, cooling down, or out of plan.
  - "mine": only their own accounts.

Two more per user and pool pick accounts within what share/use allow:

* skip: account ids the user left out of their rotation. They are never
  used for that user's requests (their own accounts included).
* primary: the account new conversations start on while it is healthy,
  ahead of the user's own accounts.

The terms a donor lends on (a rule, see _rule): picked (user ids), caps
(tokens per borrower per UTC day, "person", and for every borrower together,
"total"; 0 is none), stop_at (plan usage percent at which the account stops
serving others; 100 is never) and models (the public model ids others may
run on it; empty is all). The pool-wide rule sits beside share; accounts
maps a credential id to a whole rule of its own (share included) that
replaces the pool-wide one for that account. Caps on the pool-wide rule
count every account it governs together.

Before share/use existed the only setting was own_only, a two-way opt-out.
A row without share/use still reads that way, and every write keeps an
own_only mirror that is at least as private as the new settings, so code
rolled back to the old reader never shares more than the user chose.
"""

from __future__ import annotations

import contextlib
import contextvars
import importlib
import json
import re
import time

from .. import accounts, db, usage_recovery
from ..crypto import DecryptionError
from ..providers import creds, registry

POOL_KINDS = registry.pool_kinds()
POOL_KIND_SET = frozenset(POOL_KINDS)
POOL_LABELS = {spec.id: spec.pool_label or spec.label for spec in registry.pools()}

SHARE_LEVELS = ("platform", "everyone", "contributors", "picked", "private")
# Sharing with a whole group: what counts as contributing to a pool.
LENDING_LEVELS = ("platform", "everyone", "contributors")
MAX_PICKED = 50
MAX_RULE_MODELS = 500
USE_MODES = ("pool", "mine")
DEFAULT_PREF = {"share": "everyone", "use": "pool"}
# Pools whose keys bill their owner per token start private: nobody else is
# routed onto them until the owner turns Sharing on.
DEFAULT_SHARE = {spec.id: spec.default_share for spec in registry.pools() if spec.default_share != "everyone"}


def _source_cfg(kind: str) -> dict:
    sid = source_id(kind)
    row = db.fetchone_memo("SELECT config FROM sources WHERE id=?", (sid,))
    try:
        data = json.loads((row["config"] if row else None) or "{}")
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def source_id(kind: str) -> int:
    if kind not in POOL_KIND_SET:
        raise ValueError(f"unknown pool kind {kind!r}")
    return registry.get(kind).ensure()


def own_access(kind: str, user_id: int) -> dict:
    """The provider's verdict on this user's own linked accounts alone."""
    if kind not in POOL_KIND_SET:
        raise ValueError(f"unknown pool kind {kind!r}")
    return registry.get(kind).own_access(user_id)


def admin_policy(kind: str) -> dict:
    """Site-wide switches. Missing keys keep today's defaults."""
    if kind not in POOL_KIND_SET:
        raise ValueError(f"unknown pool kind {kind!r}")
    cfg = _source_cfg(kind)
    return {
        "pool_shared": cfg.get("pool_shared", True) is not False,
        "open_access": cfg.get("open_access", False) is True,
        "allow_platform": cfg.get("allow_platform", True) is not False,
    }


def set_admin_policy(kind: str, *, pool_shared: bool, open_access: bool, allow_platform: bool | None = None) -> None:
    if kind not in POOL_KIND_SET:
        raise ValueError(f"unknown pool kind {kind!r}")
    sid = source_id(kind)
    # Read-modify-write inside one transaction: concurrent admin saves must
    # not silently drop each other's switch.
    with db.tx() as conn:
        row = conn.execute("SELECT config FROM sources WHERE id=? FOR UPDATE", (sid,)).fetchone()
        try:
            data = json.loads((row["config"] if row else None) or "{}")
            cfg = data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, TypeError):
            cfg = {}
        cfg["pool_shared"] = bool(pool_shared)
        cfg["open_access"] = bool(open_access)
        if allow_platform is not None:
            cfg["allow_platform"] = bool(allow_platform)
        conn.execute("UPDATE sources SET config=? WHERE id=?", (json.dumps(cfg), sid))


# Pools that hold an account out for HOLD_HOURS when its plan usage rises with
# no Fuse traffic (its owner is using it elsewhere). The hold withholds the
# account from other users only; pool_pick never applies it to the owner.
GUARD_KINDS = tuple(spec.id for spec in registry.pools() if spec.guard)


def guard_enabled(kind: str) -> bool:
    if kind not in GUARD_KINDS:
        return False
    return _source_cfg(kind).get("offpool_usage_guard", True) is not False


def set_guard(kind: str, enabled: bool) -> None:
    """Turning a guard off releases every account it is holding."""
    if kind not in GUARD_KINDS:
        raise ValueError(f"no usage guard for {kind!r}")
    sid = source_id(kind)
    with db.tx() as conn:
        row = conn.execute("SELECT config FROM sources WHERE id=? FOR UPDATE", (sid,)).fetchone()
        try:
            data = json.loads((row["config"] if row else None) or "{}")
            cfg = data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, TypeError):
            cfg = {}
        cfg["offpool_usage_guard"] = bool(enabled)
        conn.execute("UPDATE sources SET config=? WHERE id=?", (json.dumps(cfg), sid))
        if not enabled:
            conn.execute("UPDATE credentials SET pool_held_until=NULL WHERE source_id=?", (sid,))


def _parse_prefs(raw) -> dict:
    try:
        data = json.loads(raw or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def user_prefs(user_id: int) -> dict:
    row = db.fetchone_memo("SELECT pool_prefs FROM users WHERE id=?", (int(user_id),))
    if row is None:
        return {}
    try:
        return _parse_prefs(row["pool_prefs"])
    except (KeyError, IndexError):
        return {}


def _normalize(item, kind: str = "") -> dict:
    item = item if isinstance(item, dict) else {}
    legacy_private = item.get("own_only") is True
    share = item.get("share")
    if share not in SHARE_LEVELS:
        share = "private" if legacy_private else DEFAULT_SHARE.get(kind, DEFAULT_PREF["share"])
    use = item.get("use")
    if use not in USE_MODES:
        use = "mine" if legacy_private else DEFAULT_PREF["use"]
    return {"share": share, "use": use}


def user_pref(user_id: int, kind: str) -> dict:
    """What the user saved for this pool, before the admin switch applies."""
    if kind not in POOL_KIND_SET:
        return dict(DEFAULT_PREF)
    return _normalize(user_prefs(user_id).get(kind), kind)


def effective_pref(user_id: int, kind: str) -> dict:
    """The sharing and routing actually in force for this user."""
    if not admin_policy(kind)["pool_shared"]:
        return {"share": "private", "use": "mine"}
    saved = user_pref(user_id, kind)
    use = "mine" if saved["share"] == "private" else saved["use"]
    return {"share": saved["share"], "use": use}


def set_user_pref(user_id: int, kind: str, *, share: str | None = None, use: str | None = None) -> dict:
    if kind not in POOL_KIND_SET:
        raise ValueError(f"unknown pool kind {kind!r}")
    if share is not None and share not in SHARE_LEVELS:
        raise ValueError(f"unknown share level {share!r}")
    if use is not None and use not in USE_MODES:
        raise ValueError(f"unknown routing mode {use!r}")
    uid = int(user_id)
    with db.tx() as conn:
        row = conn.execute("SELECT pool_prefs FROM users WHERE id=? FOR UPDATE", (uid,)).fetchone()
        prefs = _parse_prefs(row["pool_prefs"] if row else None)
        old = prefs.get(kind)
        pref = _normalize(old, kind)
        if share is not None:
            pref["share"] = share
        if use is not None:
            pref["use"] = use
        item = dict(old) if isinstance(old, dict) else {}
        item.update(pref)
        # Rollback mirror: the old reader treats own_only as fully private.
        item["own_only"] = pref["share"] != "everyone" or pref["use"] == "mine"
        prefs[kind] = item
        conn.execute("UPDATE users SET pool_prefs=? WHERE id=?", (json.dumps(prefs), uid))
    _invalidate_shares(kind)
    return pref


_NO_CHOICE = {"skip": frozenset(), "primary": None}
# Bounds what one form post can store in users.pool_prefs.
MAX_SKIP = 200


def _parse_choice(item) -> dict:
    item = item if isinstance(item, dict) else {}
    skip = set()
    raw = item.get("skip")
    for val in raw if isinstance(raw, list) else []:
        try:
            skip.add(int(val))
        except (TypeError, ValueError):
            continue
    try:
        primary = int(item["primary"]) if item.get("primary") is not None else None
    except (TypeError, ValueError):
        primary = None
    return {"skip": frozenset(skip), "primary": None if primary in skip else primary}


def account_choice(user_id: int | None, kind: str) -> dict:
    """The accounts this user left out and the one they start on.

    Like share/use, it applies only while the admin shares the pool.
    """
    if user_id is None or kind not in POOL_KIND_SET or not admin_policy(kind)["pool_shared"]:
        return dict(_NO_CHOICE)
    return _parse_choice(user_prefs(int(user_id)).get(kind))


def primary_account(user_id: int | None, kind: str) -> int | None:
    return account_choice(user_id, kind)["primary"]


def set_account_choice(user_id: int, kind: str, *, skip, primary: int | None) -> dict:
    if kind not in POOL_KIND_SET:
        raise ValueError(f"unknown pool kind {kind!r}")
    skip = sorted({int(v) for v in skip})
    if len(skip) > MAX_SKIP:
        raise ValueError("too many accounts")
    primary = int(primary) if primary is not None and int(primary) not in skip else None
    uid = int(user_id)
    with db.tx() as conn:
        row = conn.execute("SELECT pool_prefs FROM users WHERE id=? FOR UPDATE", (uid,)).fetchone()
        prefs = _parse_prefs(row["pool_prefs"] if row else None)
        old = prefs.get(kind)
        item = dict(old) if isinstance(old, dict) else {}
        item["skip"] = skip
        item["primary"] = primary
        prefs[kind] = item
        conn.execute("UPDATE users SET pool_prefs=? WHERE id=?", (json.dumps(prefs), uid))
    return {"skip": frozenset(skip), "primary": primary}


def uses_shared_pool(user_id: int | None, kind: str) -> bool:
    """Whether this user's requests may fall back onto other users' accounts."""
    if user_id is None:
        return True
    if kind not in POOL_KIND_SET:
        return True
    return effective_pref(int(user_id), kind)["use"] == "pool"


def contributes(user_id: int | None, kind: str) -> bool:
    """A live account of this user's is shared in this pool.

    That is what "contributors" sharing asks of a caller, and what the Z.AI
    cross-unlock asks of an x.ai or OpenAI donor. A dead or private account
    does not count, nor one lent only to people picked by name, nor one that
    is never lent to anyone (a NanoGPT key that can spend its owner's
    balance, a Refuseless key without credit).
    """
    if user_id is None or kind not in POOL_KIND_SET:
        return False
    uid = int(user_id)
    if not admin_policy(kind)["pool_shared"]:
        return False
    lending = user_lending(uid, kind)
    if kind == "refuseless":
        from .refuseless import credential_is_authed, out_of_credits

        def live(row):
            extra = accounts.cred_extra(row)
            return credential_is_authed(row, extra) and not out_of_credits(extra)
    else:
        # Use the same per-row eligibility check as the provider's shared access.
        live = getattr(importlib.import_module(f"{__package__}.{kind}"), f"_{kind}_live")
    for row in creds.own_rows(source_id(kind), uid):
        rule = lending["accounts"].get(int(row["id"])) or lending["rule"]
        if rule["share"] in LENDING_LEVELS and _live(row, live):
            return True
    return False


def ui_state(user_id: int, kind: str) -> dict:
    admin = admin_policy(kind)
    saved = user_pref(user_id, kind)
    eff = effective_pref(user_id, kind)
    shared = bool(admin["pool_shared"])
    return {
        "kind": kind,
        "label": POOL_LABELS.get(kind, kind),
        "pool_shared": shared,
        "open_access": bool(admin["open_access"]),
        "allow_platform": bool(admin["allow_platform"]),
        "share": eff["share"],
        "use": eff["use"],
        "saved_share": saved["share"],
        "saved_use": saved["use"],
        "own_only": eff["use"] == "mine",
        "uses_shared": eff["use"] == "pool",
        "can_override": shared,
    }


def _live(row, live) -> bool:
    try:
        return bool(live(row))
    except (DecryptionError, accounts.CredentialDataError):
        return False


def pool_has_live(kind: str, user_id: int | None, live, *, member: bool | None = None) -> bool:
    """Some account this user would be routed onto passes `live`. An access
    check, so a request's terms (models, caps) do not apply."""
    token = _request.set(None)
    try:
        rows = load_credentials(source_id(kind), kind, user_id, member=member)
    finally:
        _request.reset(token)
    return any(_live(row, live) for row in rows)


def grant_open_access(user_id: int, kind: str, live) -> bool:
    """Open access admits a user without an account of their own, but only
    onto accounts their routing can actually reach: a pool whose only live
    accounts are private or contributor-only must not read as unlocked."""
    if not uses_shared_pool(user_id, kind):
        return False
    if not admin_policy(kind)["open_access"]:
        return False
    return pool_has_live(kind, user_id, live, member=True)


def grant_shared(user_id: int, kind: str, live) -> bool:
    """A live account shared with everyone on Fuse, or with this user by
    name, admits them without an account of their own or open access, onto
    those accounts only (member=False keeps "everyone" ones out)."""
    if not uses_shared_pool(user_id, kind):
        return False
    return pool_has_live(kind, user_id, live, member=False)


def with_open_access(user_id: int, kind: str, own: dict, live) -> dict:
    """`live(row)` says whether one credential row can serve requests."""
    if own.get("ok"):
        return own
    if grant_open_access(user_id, kind, live):
        return {"ok": True, "reason": "open"}
    if grant_shared(user_id, kind, live):
        return {"ok": True, "reason": "shared"}
    return own


def _member(user_id: int, kind: str) -> bool:
    """The user has access to the pool in their own right (what "everyone"
    sharing asks), not only because someone shared with them by name or
    with all of Fuse."""
    state = registry.get(kind).access(user_id)
    return bool(state.get("ok")) and state.get("reason") != "shared"


def donated_by(row) -> int | None:
    try:
        val = row["donated_by"]
    except (KeyError, IndexError, TypeError):
        return None
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


# Chat Completions fields a request on another user's account may carry:
# generation controls, function tools and reasoning. Anything else (n, which
# bills every extra choice; provider search and server-side tools; service
# tiers; ...) can multiply or extend what the request costs its donor.
BORROWED_FIELDS = frozenset(
    {
        "model", "messages", "stream", "stream_options", "temperature", "top_p", "top_k", "min_p",
        "max_tokens", "max_completion_tokens", "stop", "seed", "presence_penalty", "frequency_penalty",
        "repetition_penalty", "logit_bias", "logprobs", "top_logprobs", "response_format", "tools",
        "tool_choice", "parallel_tool_calls", "user", "reasoning_effort", "thinking", "prompt_cache_key",
    }
)


def borrowed(row, user_id: int | None) -> bool:
    """`row` belongs to another user than the caller."""
    donor = donated_by(row)
    return donor is not None and (user_id is None or donor != int(user_id))


def strip_borrowed(payload: dict, fields=BORROWED_FIELDS) -> dict:
    """`payload` without the fields a borrowed request may not carry, and
    without tools other than functions (provider-side search and the like)."""
    out = {k: v for k, v in payload.items() if k in fields}
    tools = out.get("tools")
    if isinstance(tools, list):
        kept = [t for t in tools if isinstance(t, dict) and t.get("type", "function") == "function"]
        if kept:
            out["tools"] = kept
        else:
            for key in ("tools", "tool_choice", "parallel_tool_calls"):
                out.pop(key, None)
    choice = out.get("tool_choice")
    if isinstance(choice, dict) and choice.get("type", "function") != "function":
        out.pop("tool_choice")
    return out


def lent_payload(payload: dict, row, user_id: int | None) -> dict:
    """The request as sent on `row`: unchanged on the caller's own account,
    stripped to BORROWED_FIELDS on anyone else's."""
    return strip_borrowed(payload) if borrowed(row, user_id) else payload


_SHARE_TTL = 30.0
_share_cache: dict[str, tuple[float, dict[int, dict]]] = {}
# Bumped by every invalidation, so a read that raced a write is not cached.
_share_gen: dict[str, int] = {}


def _invalidate_shares(kind: str) -> None:
    _share_gen[kind] = _share_gen.get(kind, 0) + 1
    _share_cache.pop(kind, None)


def _default_share(kind: str) -> str:
    return DEFAULT_SHARE.get(kind, DEFAULT_PREF["share"])


def _ids(raw, cap: int) -> tuple[int, ...]:
    out: list[int] = []
    for val in raw if isinstance(raw, (list, tuple)) else []:
        try:
            num = int(val)
        except (TypeError, ValueError):
            continue
        if num not in out:
            out.append(num)
    return tuple(out[:cap])


def _count(raw) -> int:
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def _rule(item, share: str) -> dict:
    """One set of lending terms: who (share, picked) and on what terms."""
    item = item if isinstance(item, dict) else {}
    caps = item.get("caps") if isinstance(item.get("caps"), dict) else {}
    stop = _count(item.get("stop_at")) or 100
    models = item.get("models") if isinstance(item.get("models"), (list, tuple)) else []
    return {
        "share": share,
        "picked": _ids(item.get("picked"), MAX_PICKED),
        "caps": {"person": _count(caps.get("person")), "total": _count(caps.get("total"))},
        "stop_at": min(100, stop),
        "models": tuple(dict.fromkeys(m for m in models if isinstance(m, str) and m))[:MAX_RULE_MODELS],
    }


def _lending(item, kind: str) -> dict:
    """{"rule": the pool-wide terms, "accounts": {credential id: its own}}."""
    item = item if isinstance(item, dict) else {}
    own: dict[int, dict] = {}
    raw = item.get("accounts")
    for key, val in raw.items() if isinstance(raw, dict) else ():
        if not isinstance(val, dict) or val.get("share") not in SHARE_LEVELS:
            continue
        try:
            own[int(key)] = _rule(val, val["share"])
        except (TypeError, ValueError):
            continue
    return {"rule": _rule(item, _normalize(item, kind)["share"]), "accounts": own}


def user_lending(user_id: int, kind: str) -> dict:
    """The terms this user saved for this pool, before the admin switches."""
    return _lending(user_prefs(user_id).get(kind), kind)


def _stored_rule(rule: dict) -> dict:
    clean = _rule(rule, rule.get("share") if rule.get("share") in SHARE_LEVELS else "private")
    return {**clean, "picked": list(clean["picked"]), "models": list(clean["models"])}


def set_lending(user_id: int, kind: str, rule: dict, accounts_: dict[int, dict]) -> dict:
    """Save the pool-wide terms (picked, caps, stop_at, models; share stays
    set_user_pref's) and replace every account's own rule with accounts_."""
    if kind not in POOL_KIND_SET:
        raise ValueError(f"unknown pool kind {kind!r}")
    uid = int(user_id)
    with db.tx() as conn:
        row = conn.execute("SELECT pool_prefs FROM users WHERE id=? FOR UPDATE", (uid,)).fetchone()
        prefs = _parse_prefs(row["pool_prefs"] if row else None)
        old = prefs.get(kind)
        item = dict(old) if isinstance(old, dict) else {}
        terms = _stored_rule(rule)
        terms.pop("share")
        # NanoGPT used this slot for routing before lending used it for a list.
        if kind == "nanogpt" and isinstance(item.get("models"), dict):
            item.setdefault("provider_prefs", item["models"])
        item.update(terms)
        item["accounts"] = {str(int(cid)): _stored_rule(own) for cid, own in accounts_.items()}
        prefs[kind] = item
        conn.execute("UPDATE users SET pool_prefs=? WHERE id=?", (json.dumps(prefs), uid))
    _invalidate_shares(kind)
    return user_lending(uid, kind)


def _lendings(kind: str) -> dict[int, dict]:
    """Every donor's lending terms in this pool (see _lending), for users
    whose pool_prefs hold an entry for it.

    Cached briefly: this would otherwise parse every users.pool_prefs row on
    every pooled request. Writes through set_user_pref and set_lending
    invalidate the entry. A user missing from the map (one created since the
    fill included) has the pool's default.
    """
    if kind not in POOL_KIND_SET:
        return {}
    hit = _share_cache.get(kind)
    now = time.time()
    if hit and now - hit[0] < _SHARE_TTL:
        return dict(hit[1])
    gen = _share_gen.get(kind, 0)
    out: dict[int, dict] = {}
    for row in db.fetchall("SELECT id, pool_prefs FROM users"):
        try:
            data = _parse_prefs(row["pool_prefs"])
            uid = int(row["id"])
        except (KeyError, IndexError, TypeError, ValueError):
            continue
        if kind in data:
            out[uid] = _lending(data[kind], kind)
    if _share_gen.get(kind, 0) == gen:
        _share_cache[kind] = (now, out)
    return dict(out)


def share_level(kind: str, donor_id: int | None) -> str:
    """How widely this donor's accounts are shared ("everyone" for none)."""
    if donor_id is None:
        return "everyone"
    if not admin_policy(kind)["pool_shared"]:
        return "private"
    found = _lendings(kind).get(int(donor_id))
    return found["rule"]["share"] if found else _default_share(kind)


def account_share(kind: str, row) -> str:
    """How widely this one account is shared, its own rule included."""
    donor = donated_by(row)
    if donor is None or not admin_policy(kind)["pool_shared"]:
        return share_level(kind, donor)
    found = _lendings(kind).get(donor) or _lending({}, kind)
    return (found["accounts"].get(int(row["id"])) or found["rule"])["share"]


# One routed request (api._run_chat sets it): the public model id asked for,
# why lent accounts were left out ("model", "capped") and, per lent account,
# the plan usage at which it stops serving this caller (pick_account reads it).
_request: contextvars.ContextVar[dict | None] = contextvars.ContextVar("pool_request", default=None)


@contextlib.contextmanager
def request(model: str):
    token = _request.set({"model": str(model or ""), "skipped": set(), "stop_at": {}})
    try:
        yield
    finally:
        _request.reset(token)


def stop_at(cred_id: int) -> int | None:
    req = _request.get()
    return req["stop_at"].get(int(cred_id)) if req else None


def skipped() -> frozenset:
    req = _request.get()
    return frozenset(req["skipped"]) if req else frozenset()


_USE_TTL = 20.0
_use_cache: dict[int, tuple[float, str, dict]] = {}


def used_today(source_id: int) -> dict[tuple[int | None, int], int]:
    """Tokens each user ran on each credential of this source since 00:00
    UTC, by (credential id, user id). Cached briefly, so a cap may let one
    or two requests past it."""
    day = db.now()[:10]
    now = time.time()
    hit = _use_cache.get(int(source_id))
    if hit and hit[1] == day and now - hit[0] < _USE_TTL:
        return hit[2]
    out: dict[tuple[int | None, int], int] = {}
    for row in db.fetchall(
        "SELECT credential_id, user_id, SUM(total_tokens) AS n FROM usage_events"
        " WHERE source_id=? AND created_at>=? GROUP BY credential_id, user_id",
        (int(source_id), day + "T00:00:00Z"),
    ):
        cid = int(row["credential_id"]) if row["credential_id"] is not None else None
        out[(cid, int(row["user_id"]))] = int(row["n"] or 0)
    _use_cache[int(source_id)] = (now, day, out)
    return out


_UNITS = {"": 1, "k": 1_000, "m": 1_000_000, "b": 1_000_000_000}


def parse_tokens(raw) -> int:
    """'250k', '2M', '1,500,000' or '' (no limit) as a daily token cap."""
    text = re.sub(r"[\s,_]", "", str(raw or "")).lower().removesuffix("tokens")
    if not text:
        return 0
    found = re.fullmatch(r"(\d{1,12}(?:\.\d+)?)([kmb]?)", text)
    if not found:
        raise ValueError("Daily limits take a number of tokens, like 200k or 2M.")
    return int(float(found.group(1)) * _UNITS[found.group(2)])


def tokens_text(n: int) -> str:
    """A daily cap as the forms show it: 250k, 2M; "" for none."""
    if not n:
        return ""
    if n % 1_000_000 == 0:
        return f"{n // 1_000_000}M"
    if n % 1_000 == 0:
        return f"{n // 1_000}k"
    return str(n)


def over_cap(caps: dict, used: dict, scope, owner: int, user_id: int) -> bool:
    """user_id reached a cap on the credentials in scope (None: all of them)."""
    if not caps["person"] and not caps["total"]:
        return False
    theirs = lent = 0
    for (cid, who), n in used.items():
        if scope is not None and cid not in scope or who == owner:
            continue
        lent += n
        if who == user_id:
            theirs += n
    return bool(caps["person"] and theirs >= caps["person"] or caps["total"] and lent >= caps["total"])


def filter_credentials(rows, kind: str, user_id: int | None, *, chosen: bool = True, member: bool | None = None,
                       single: bool = False):
    """Keep only the donated accounts this user may be routed onto.

    The caller's own accounts always stay. Everyone else's stay only when
    the caller routes through the shared pool and the account's rule admits
    the caller: "platform" admits any caller, "everyone" a caller with access
    to the pool in their own right (member; worked out when None),
    "contributors" a caller who shares a live account here too, "picked" the
    users it names, and "private" nobody. A caller with no user (system
    work) reaches only accounts shared with everyone or all of Fuse.
    During a routed request (request()), an account that does not lend the
    model asked for, or whose caps the caller reached, goes too.
    With chosen, the accounts the caller left out of their rotation go too.
    """
    out = _reachable(rows, kind, user_id, member, single=single)
    if chosen and user_id is not None:
        skip = account_choice(user_id, kind)["skip"]
        if skip:
            out = [row for row in out if int(row["id"]) not in skip]
    return out


def _reachable(rows, kind: str, user_id: int | None, member: bool | None = None, *, single: bool = False):
    rows = list(rows)
    uid = int(user_id) if user_id is not None else None
    if uid is not None and not uses_shared_pool(uid, kind):
        return [row for row in rows if donated_by(row) == uid]
    admin = admin_policy(kind)
    if not admin["pool_shared"]:
        return []
    lendings = _lendings(kind)
    default = _lending({}, kind)
    req = _request.get()
    used = None
    contributor: bool | None = None
    lendable = None
    if kind == "nanogpt":
        # A NanoGPT key that can spend its owner's balance is never lent.
        from .nanogpt import lendable_row as lendable
    owned: dict[int, list[int]] = {}
    for row in rows:
        donor = donated_by(row)
        if donor is not None:
            owned.setdefault(donor, []).append(int(row["id"]))
    # Only sharing by name or with all of Fuse admits a caller who has no
    # access in their own right; with none of it in the pool, every caller
    # here has it (the access check already let them in).
    by_name = member is False or any(
        rule["share"] in ("platform", "picked")
        for found in lendings.values() for rule in (found["rule"], *found["accounts"].values()))
    out = []
    for row in rows:
        donor = donated_by(row)
        if uid is not None and donor == uid:
            out.append(row)
            continue
        if lendable is not None and not lendable(row):
            continue
        if donor is None:
            out.append(row)
            continue
        cid = int(row["id"])
        lending = lendings.get(donor, default)
        rule = lending["accounts"].get(cid) or lending["rule"]
        level = rule["share"]
        if level == "platform" and not admin["allow_platform"]:
            level = "everyone"
        if level == "private" or level == "picked" and uid not in rule["picked"]:
            continue
        if level == "contributors":
            if uid is None:
                continue
            if contributor is None:
                contributor = contributes(uid, kind)
            if not contributor:
                continue
        if level == "everyone" and uid is not None and by_name:
            if member is None:
                member = _member(uid, kind)
            if not member:
                continue
        if req is not None:
            if rule["models"] and req["model"] and req["model"] not in rule["models"]:
                req["skipped"].add("model")
                continue
            if uid is not None and (rule["caps"]["person"] or rule["caps"]["total"]):
                if used is None:
                    sid = source_id(kind)
                    used = used_today(sid)
                # A pin reads just one account. A pool-wide cap still counts
                # every enabled sibling governed by the same lending rule.
                if single and cid not in lending["accounts"]:
                    owned[donor] = [int(c["id"]) for c in db.fetchall(
                        "SELECT id FROM credentials WHERE source_id=? AND donated_by=? AND disabled=0",
                        (sid, donor))]
                scope = {cid} if cid in lending["accounts"] else {
                    c for c in owned.get(donor, ()) if c not in lending["accounts"]}
                if usage_recovery.uncertain(sid, scope, donor, uid, rule["caps"]):
                    req["skipped"].add("accounting")
                    continue
                if over_cap(rule["caps"], used, scope, donor, uid):
                    req["skipped"].add("capped")
                    continue
            if rule["stop_at"] < 100:
                req["stop_at"][cid] = rule["stop_at"]
        out.append(row)
    return out


def shared_models(kind: str, user_id: int | None) -> frozenset | None:
    """The models this user may run here when every account they reach is
    someone else's and lends only some models; None when nothing narrows it."""
    if user_id is None or kind not in POOL_KIND_SET:
        return None
    lendings = _lendings(kind)
    if not any(found["rule"]["models"] or any(r["models"] for r in found["accounts"].values())
               for found in lendings.values()):
        return None
    default = _lending({}, kind)
    allowed: set[str] = set()
    token = _request.set(None)
    try:
        rows = load_credentials(source_id(kind), kind, user_id)
    finally:
        _request.reset(token)
    for row in rows:
        donor = donated_by(row)
        if donor is None or donor == int(user_id):
            return None
        lending = lendings.get(donor, default)
        rule = lending["accounts"].get(int(row["id"])) or lending["rule"]
        if not rule["models"]:
            return None
        allowed.update(rule["models"])
    return frozenset(allowed) if allowed else None


_ROUTING_FIELDS = ("id, source_id, donated_by, disabled, pool_held_until, last_usage_percent, "
                   "week_tokens, week_start, extra, secret")


def load_credentials(source_id: int, kind: str, user_id: int | None, *, member: bool | None = None,
                     only_id: int | None = None):
    """Read a pin directly. For a cold pick, check sharing before loading
    encrypted fields. NanoGPT needs the actual billing snapshot to lend."""
    where = "FROM credentials WHERE source_id=? AND disabled=0"
    if only_id is not None:
        rows = db.fetchall(f"SELECT {_ROUTING_FIELDS} {where} AND id=?", (source_id, only_id))
        return filter_credentials(rows, kind, user_id, member=member, single=True)
    if user_id is not None and not uses_shared_pool(user_id, kind):
        rows = db.fetchall(f"SELECT {_ROUTING_FIELDS} {where} AND donated_by=? ORDER BY id", (source_id, user_id))
        return filter_credentials(rows, kind, user_id, member=member)
    if kind == "nanogpt":
        rows = db.fetchall(f"SELECT {_ROUTING_FIELDS} {where} ORDER BY id", (source_id,))
        return filter_credentials(rows, kind, user_id, member=member)
    identities = db.fetchall(f"SELECT id, donated_by {where}", (source_id,))
    allowed = {r["id"]: r["donated_by"] for r in filter_credentials(identities, kind, user_id, member=member)}
    if not allowed:
        return []
    marks = ",".join("?" for _ in allowed)
    rows = db.fetchall(f"SELECT {_ROUTING_FIELDS} {where} AND id IN ({marks}) ORDER BY id", (source_id, *allowed))
    # A disabled row could have been re-linked under a different owner.
    return [r for r in rows if r["donated_by"] == allowed[r["id"]]]
