"""User endpoints: inference servers users add on Sources, an admin approves,
and owners may share (app/sources/custom_endpoint.py serves them).

Instance switches (config.env): USER_ENDPOINTS_ENABLED turns the feature on;
USER_ENDPOINTS_REQUIRE_APPROVAL (default on) makes an admin approve every
endpoint, and every change to one, before anyone but its owner may use it;
USER_ENDPOINTS_ALLOW_SHARE_ALL lets owners share with everyone.

One sources row (type 'endpoint') per endpoint. Its config holds:
  owner, owner_email, slug (never changes; model ids are ep/<slug>/<model>)
  share: "private", "picked" (people the owner invited) or "everyone"
  mode: "normal" or "chat_only" (borrowed requests get no tools), set by the admin
  latest / approved: {name, kind, url, headers: [{name, value}], secret_names}
  review: {status, reason, checks, submitted_at, reviewed_at, reviewed_by}
Secret header values are one credential row per version (label "latest" or
"approved", donated_by the owner). The owner always uses latest, approved or
not; others use approved only. Changing anything but secret values, the
sharing or which models show needs a new approval; approved stays live
meanwhile. A new secret value under an existing header goes live at once.

Who else may use it: endpoint_access rows. An endpoint shared with everyone,
or with an invited user, appears on their Sources off; they turn it on after a
warning (enabled, warned_at), or hide it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from uuid import uuid4

import httpx

from . import db, notices
from .config import settings
from .crypto import encrypt
from .providers.endpoint_kinds import BY_ID as KINDS
from .sources import custom_endpoint
from .sources.endpoint_net import EndpointError, clean_headers, clean_url, public_addresses

logger = logging.getLogger(__name__)

TYPE = custom_endpoint.TYPE
SHARES = ("private", "picked", "everyone")
MODES = ("normal", "chat_only")
NAME_MAX = 60
REASON_MAX = 300


def enabled() -> bool:
    return bool(settings.user_endpoints_enabled)


def _cfg(row) -> dict:
    try:
        data = json.loads((row["config"] if row else None) or "{}")
    except (json.JSONDecodeError, TypeError):
        return {}
    return data if isinstance(data, dict) else {}


def _owner(cfg: dict) -> int:
    try:
        return int(cfg.get("owner") or 0)
    except (TypeError, ValueError):
        return 0


def _shared_with(cfg: dict, access) -> bool:
    """An approved endpoint its owner shares with this user (access: their endpoint_access row)."""
    if not isinstance(cfg.get("approved"), dict):
        return False
    share = cfg.get("share")
    if share == "everyone":
        return bool(settings.user_endpoints_allow_share_all)
    return share == "picked" and bool(access and access["invited"])


def _access_rows(user_id: int) -> dict[int, dict]:
    return {int(r["source_id"]): r for r in db.fetchall_memo(
        "SELECT source_id, invited, enabled, hidden, warned_at FROM endpoint_access WHERE user_id=?", (int(user_id),))}


def visible_ids(user_id: int | None) -> frozenset[int]:
    """The endpoints this user may list and route: their own, and approved
    ones shared with them that they turned on."""
    if not enabled() or not user_id:
        return frozenset()
    uid = int(user_id)
    access = _access_rows(uid)
    out = set()
    for row in db.fetchall_memo("SELECT id, config FROM sources WHERE type=? AND enabled=1", (TYPE,)):
        cfg = _cfg(row)
        found = access.get(int(row["id"]))
        if _owner(cfg) == uid or (found and found["enabled"] and _shared_with(cfg, found)):
            out.add(int(row["id"]))
    return frozenset(out)


def _slug_row(slug: str, user_id: int | None):
    ids = visible_ids(user_id)
    for row in db.fetchall("SELECT * FROM sources WHERE type=? AND enabled=1", (TYPE,)):
        if int(row["id"]) in ids and _cfg(row).get("slug") == slug:
            return row, db.fetchall("SELECT * FROM credentials WHERE source_id=? AND disabled=0", (row["id"],))
    return None


async def pick(model: str, user_id: int | None):
    """(source, model) for an ep/<slug>/<model> id this user may use, else None."""
    from . import sources

    slug, _rest = custom_endpoint.split(model)
    if not slug:
        return None
    found = await asyncio.to_thread(_slug_row, slug, user_id)
    src = sources._build(*found) if found else None
    return (src, model) if src else None


async def model_rows(user, source_id: int) -> list[dict] | None:
    """The endpoint's models as this user gets them, with their on/off state;
    None unless the user may use it."""
    from . import sources
    from .providers import model_prefs

    uid = int(user["id"])

    def read():
        if int(source_id) not in visible_ids(uid):
            return None
        row = db.fetchone("SELECT * FROM sources WHERE id=?", (source_id,))
        return (row, db.fetchall("SELECT * FROM credentials WHERE source_id=? AND disabled=0", (source_id,))) if row else None

    found = await asyncio.to_thread(read)
    src = sources._build(*found) if found else None
    if src is None:
        return None
    try:
        names = await asyncio.wait_for(src.models(user_id=uid), 20)
    except asyncio.TimeoutError:
        names = src.cached_models(uid)
    return await asyncio.to_thread(model_prefs.rows, TYPE, uid, names)


def denial(model: str) -> str:
    return (f"Endpoint: not available. {model} belongs to a user endpoint that is turned off for you, no longer "
            "shared, removed or not approved. Turn it on under Sources, or pick another model.")


# --- Settings ----------------------------------------------------------------

def own_secrets(user, source_id: int) -> dict:
    """The stored secret values of the owner's endpoint (a form left them blank)."""
    with db.tx() as conn:
        _own_row(conn, user["id"], source_id)
        return _secret_values_in(conn, source_id, "latest")


def parse(data: dict, stored_secrets: dict | None = None) -> tuple[dict, dict]:
    """(settings, secret values) from the wizard's fields. A secret header left
    blank keeps its stored value."""
    if not isinstance(data, dict):
        raise EndpointError("Invalid request.")
    name = " ".join(str(data.get("name") or "").split())[:NAME_MAX]
    if not name:
        raise EndpointError("Give the endpoint a name.")
    kind = str(data.get("kind") or "")
    if kind not in KINDS:
        raise EndpointError("Pick what the server runs.")
    url = clean_url(str(data.get("url") or ""))
    stored = stored_secrets or {}
    raw = data.get("headers") if isinstance(data.get("headers"), list) else []
    filled = []
    for item in raw:
        if isinstance(item, dict) and item.get("secret") and not str(item.get("value") or "").strip():
            kept = stored.get(str(item.get("name") or "").strip())
            if kept:
                item = {**item, "value": kept}
            elif str(item.get("name") or "").strip():
                raise EndpointError(f"Enter the value of {str(item.get('name')).strip()[:64]}.")
        filled.append(item)
    headers = clean_headers(filled)
    plain = [{"name": h["name"], "value": h["value"]} for h in headers if not h["secret"]]
    secrets = {h["name"]: h["value"] for h in headers if h["secret"]}
    return {"name": name, "kind": kind, "url": url, "headers": plain, "secret_names": sorted(secrets)}, secrets


def _host(url: str) -> str:
    from .search.ssrf import host_of

    return host_of(url)


def _slug(conn, name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:32].strip("-") or "endpoint"
    taken = {_cfg(r).get("slug") for r in conn.execute("SELECT config FROM sources WHERE type=?", (TYPE,)).fetchall()}
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    return slug


def _put_secret(conn, source_id: int, which: str, owner: int, secrets: dict) -> None:
    row = conn.execute("SELECT id FROM credentials WHERE source_id=? AND label=? ORDER BY id LIMIT 1",
                       (source_id, which)).fetchone()
    blob = encrypt(json.dumps(secrets))
    if row:
        conn.execute("UPDATE credentials SET secret=?, disabled=0, donated_by=? WHERE id=?", (blob, owner, row["id"]))
    else:
        conn.execute(
            """INSERT INTO credentials (source_id, label, secret, extra, week_start, donated_by, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (source_id, which, blob, encrypt("{}"), db.iso_week_start(), owner, db.now()),
        )


async def run_checks(settings_: dict, secrets: dict) -> list[dict]:
    """What the owner and the admin see before approving: the address is
    public, /models answers, a tiny chat works, tools are accepted. Never
    repeats a header value or the server's own words beyond its status."""
    checks: list[dict] = []
    ips = await public_addresses(settings_["url"])
    checks.append({"name": "Address", "ok": bool(ips),
                   "detail": f"Public: {', '.join(ips[:3])}" if ips else "Does not resolve, or not only to public addresses"})
    if not ips:
        return checks
    probe = custom_endpoint.EndpointSource({"id": 0, "name": settings_["name"]},
                                           {"owner": -1, "slug": "check", "latest": settings_}, [])
    headers = {**probe.headers("latest"), **secrets}
    client = custom_endpoint.endpoint_net.client(custom_endpoint.CATALOG_TIMEOUT, max_bytes=custom_endpoint.endpoint_net.CATALOG_BYTES)
    base = settings_["url"].rstrip("/")
    try:
        r = await client.get(base + "/models", headers=headers)
        rows = r.json().get("data") if r.status_code == 200 else None
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        checks.append({"name": "Models", "ok": False, "detail": f"Could not connect over https ({type(exc).__name__})"})
        return checks
    listed = [m for m in rows or [] if isinstance(m, dict) and isinstance(m.get("id"), str)]
    ids = [m["id"] for m in listed]
    if r.status_code in (401, 403):
        detail = f"HTTP {r.status_code}: the server refused the sign-in. Check the key or headers."
    else:
        detail = f"{len(ids)} model{'s' if len(ids) != 1 else ''}" if ids else f"No models listed (HTTP {r.status_code})"
    checks.append({"name": "Models", "ok": bool(ids), "detail": detail})
    if not ids:
        return checks
    # A llama.cpp router lists models it has not loaded; one already loaded answers at once.
    pick = min(listed, key=lambda m: _LOAD_ORDER.get(_load_state(m), 2))
    model, state = pick["id"], _load_state(pick)
    body = {"model": model, "messages": [{"role": "user", "content": "Reply with OK."}], "max_tokens": 16, "stream": False}
    tool = {"type": "function", "function": {"name": "ping", "description": "Check", "parameters": {"type": "object", "properties": {}}}}
    for name, extra in (("Chat", {}), ("Tools", {"tools": [tool]})):
        try:
            r = await client.post(base + "/chat/completions", headers=headers, json={**body, **extra}, timeout=CHECK_CHAT_S)
            if name == "Tools":
                ok = r.status_code == 200
                detail = "Accepts tools, so projects can use it" if ok else f"HTTP {r.status_code}: no tools, so it suits chats only"
            elif r.status_code != 200:
                ok, detail = False, f"{model[:60]}: HTTP {r.status_code}"
            else:
                ok = _generated(r)
                detail = f"{model[:60]} answered" if ok else f"{model[:60]} answered with no text"
        except httpx.HTTPError as exc:
            ok, detail = False, f"Failed ({type(exc).__name__})"
            if name == "Chat" and isinstance(exc, httpx.TimeoutException):
                detail = f"{model[:60]} did not answer within {int(CHECK_CHAT_S)} s"
                if state and state != "loaded":
                    detail += f". Your server had it {state[:20]}: it loads a model on first use. Wait a minute, then test again"
        checks.append({"name": name, "ok": ok, "detail": detail, **({"optional": True} if name == "Tools" else {})})
        if name == "Chat" and not ok:
            break
    return checks


CHECK_CHAT_S = 60.0
_LOAD_ORDER = {"loaded": 0, "loading": 1}


def _load_state(row: dict) -> str:
    """llama.cpp router's status.value for a /models row ("loaded", "unloaded", ...), "" when not stated."""
    status = row.get("status")
    value = status.get("value") if isinstance(status, dict) else status
    return value if isinstance(value, str) else ""


def _generated(r) -> bool:
    """The reply holds generated tokens: text, reasoning, a tool call, or completion tokens counted."""
    try:
        data = r.json()
        msg = (data.get("choices") or [{}])[0].get("message") or {}
        tokens = (data.get("usage") or {}).get("completion_tokens") or 0
    except (ValueError, AttributeError, IndexError, TypeError):
        return False
    return bool(msg.get("content") or msg.get("reasoning_content") or msg.get("tool_calls")) or (
        isinstance(tokens, int) and tokens > 0)


def checks_pass(checks: list[dict]) -> bool:
    return bool(checks) and all(c["ok"] for c in checks if not c.get("optional"))


# --- Owner -------------------------------------------------------------------

def _own_row(conn, user_id: int, source_id: int):
    row = conn.execute("SELECT * FROM sources WHERE id=? AND type=?" + db.for_update(conn), (source_id, TYPE)).fetchone()
    if not row or _owner(_cfg(row)) != int(user_id):
        raise LookupError("not found")
    return row


def _admins() -> list[int]:
    return [int(r["id"]) for r in db.fetchall("SELECT id FROM users WHERE is_admin=1")]


def _tell_admins(source_id: int, title: str, body: str) -> None:
    for admin in _admins():
        notices.try_post(admin, f"endpoint-review:{source_id}", title=title, body=body)


def _tell_owner(cfg: dict, source_id: int, title: str, body: str) -> None:
    if _owner(cfg):
        notices.try_post(_owner(cfg), f"endpoint:{source_id}", title=title, body=body)


def _invalidate(source_id: int | None = None) -> None:
    from .sources import invalidate_model_cache

    custom_endpoint.forget(source_id)
    invalidate_model_cache(TYPE)


def create(user, settings_: dict, secrets: dict, checks: list[dict]) -> int:
    uid = int(user["id"])
    with db.tx() as conn:
        rows = conn.execute("SELECT config FROM sources WHERE type=?" + db.for_update(conn), (TYPE,)).fetchall()
        if sum(1 for r in rows if _owner(_cfg(r)) == uid) >= settings.user_endpoints_max_per_user:
            raise EndpointError(f"You can add up to {settings.user_endpoints_max_per_user} endpoints.")
        cfg = {"owner": uid, "owner_email": str(user["email"] or ""), "slug": _slug(conn, settings_["name"]),
               "share": "private", "mode": "normal", "latest": settings_, "approved": None,
               "review": {"status": "pending", "reason": "", "checks": checks, "submitted_at": db.now(), "version": uuid4().hex}}
        conn.execute("INSERT INTO sources (type, name, enabled, config, created_at) VALUES (?,?,?,?,?)",
                     (TYPE, settings_["name"], 1, json.dumps(cfg), db.now()))
        sid = db.last_id(conn)
        _put_secret(conn, sid, "latest", uid, secrets)
    if not settings.user_endpoints_require_approval and checks_pass(checks):
        approve(None, sid, "normal", cfg["review"]["version"])
    else:
        _tell_admins(sid, "Endpoint waiting for approval",
                     f"{cfg['owner_email']} added {settings_['name']} ({_host(settings_['url'])}). Review it on Admin › Sources.")
    _invalidate(sid)
    return sid


def update(user, source_id: int, settings_: dict, secrets: dict, checks: list[dict]) -> str:
    """Save new settings. "live": only secret values changed (both versions
    take them now) or nothing needs review; "review": waits for an admin."""
    uid = int(user["id"])
    with db.tx() as conn:
        row = _own_row(conn, uid, source_id)
        cfg = _cfg(row)
        cfg["latest"] = settings_
        _put_secret(conn, source_id, "latest", uid, secrets)
        approved = cfg.get("approved")
        if isinstance(approved, dict) and approved == settings_:
            _put_secret(conn, source_id, "approved", uid, secrets)
            cfg["review"] = {**(cfg.get("review") or {}), "status": "approved", "reason": "", "checks": checks, "version": uuid4().hex}
            outcome = "live"
        else:
            cfg["review"] = {"status": "pending", "reason": "", "checks": checks, "submitted_at": db.now(), "version": uuid4().hex}
            outcome = "review"
        conn.execute("UPDATE sources SET config=? WHERE id=?", (json.dumps(cfg), source_id))
    if outcome == "review":
        if not settings.user_endpoints_require_approval and checks_pass(checks):
            approve(None, source_id, cfg.get("mode") or "normal", cfg["review"]["version"])
            outcome = "live"
        else:
            _tell_admins(source_id, "Endpoint change waiting for approval",
                         f"{cfg.get('owner_email')} changed {settings_['name']}. Review it on Admin › Sources.")
    _invalidate(source_id)
    return outcome


def set_share(user, source_id: int, share: str) -> None:
    if share not in SHARES or (share == "everyone" and not settings.user_endpoints_allow_share_all):
        raise EndpointError("Choose who may use it.")
    with db.tx() as conn:
        row = _own_row(conn, user["id"], source_id)
        cfg = _cfg(row)
        cfg["share"] = share
        conn.execute("UPDATE sources SET config=? WHERE id=?", (json.dumps(cfg), source_id))
    _invalidate(source_id)


_UNSET = object()


def set_terms(user, source_id: int, cap_person=_UNSET, cap_total=_UNSET, models=_UNSET) -> None:
    """Update only the supplied terms. An empty cap clears that limit and
    models=None allows every model. Changes require no new approval."""
    from .sources import pool_policy

    try:
        caps = {key: pool_policy.parse_tokens(value) for key, value in (("person", cap_person), ("total", cap_total))
                if value is not _UNSET}
    except ValueError as exc:
        raise EndpointError(str(exc)) from None
    if models is not _UNSET and models is not None:
        if not isinstance(models, list) or not all(isinstance(m, str) and m.strip() for m in models):
            raise EndpointError("Choose the models others may use.")
        models = list(dict.fromkeys(m.strip() for m in models))[: custom_endpoint.MAX_MODELS]
        if not models:
            raise EndpointError("Pick at least one model others may use, or let them use every model.")
    with db.tx() as conn:
        row = _own_row(conn, user["id"], source_id)
        cfg = _cfg(row)
        if caps:
            cfg["caps"] = {**custom_endpoint.caps(cfg), **caps}
        if models is not _UNSET:
            cfg["models"] = models or []
        conn.execute("UPDATE sources SET config=? WHERE id=?", (json.dumps(cfg), source_id))
    _invalidate(source_id)


def invite(user, source_id: int, email: str) -> None:
    """Let one more person find the endpoint. Says nothing about whether the
    account exists."""
    email = (email or "").strip().lower()
    with db.tx() as conn:
        _own_row(conn, user["id"], source_id)
        target = conn.execute("SELECT id FROM users WHERE LOWER(email)=?", (email,)).fetchone() if email else None
        if not target or int(target["id"]) == int(user["id"]):
            return
        n = conn.execute("SELECT COUNT(*) AS n FROM endpoint_access WHERE source_id=? AND invited=1", (source_id,)).fetchone()
        if int(n["n"]) >= settings.user_endpoints_max_invites:
            raise EndpointError(f"Share it with at most {settings.user_endpoints_max_invites} people.")
        conn.execute(
            "INSERT INTO endpoint_access (source_id, user_id, invited, updated_at) VALUES (?,?,1,?)"
            " ON CONFLICT(source_id, user_id) DO UPDATE SET invited=1, updated_at=excluded.updated_at",
            (source_id, int(target["id"]), db.now()))
    _invalidate(source_id)


def uninvite(user, source_id: int, target_id: int) -> None:
    with db.tx() as conn:
        _own_row(conn, user["id"], source_id)
        conn.execute("UPDATE endpoint_access SET invited=0, updated_at=? WHERE source_id=? AND user_id=?",
                     (db.now(), source_id, int(target_id)))
    _invalidate(source_id)


def _drop(conn, source_id: int) -> None:
    conn.execute("DELETE FROM model_routes WHERE source_id=?", (source_id,))
    conn.execute("DELETE FROM sources WHERE id=?", (source_id,))


def remove(user, source_id: int) -> None:
    with db.tx() as conn:
        _own_row(conn, user["id"], source_id)
        _drop(conn, source_id)
    _invalidate(source_id)


def forget_owner(conn, user_id: int) -> None:
    """Account deletion: the user's endpoints go with them."""
    for row in conn.execute("SELECT id, config FROM sources WHERE type=?", (TYPE,)).fetchall():
        if _owner(_cfg(row)) == int(user_id):
            _drop(conn, int(row["id"]))
    custom_endpoint.forget()


# --- Admin -------------------------------------------------------------------

class StaleReview(EndpointError):
    pass


def _review_version(cfg: dict) -> str:
    return (cfg.get("review") or {}).get("version") or "legacy"


def approve(admin_id: int | None, source_id: int, mode: str, version: str | None = None) -> None:
    """Make the endpoint's latest settings the ones everyone else gets. A new
    host turns it off for everyone who had turned it on: they see the warning
    again before using the new server."""
    if mode not in MODES:
        raise EndpointError("Unknown approval.")
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM sources WHERE id=? AND type=?" + db.for_update(conn), (source_id, TYPE)).fetchone()
        if not row:
            raise LookupError("not found")
        cfg = _cfg(row)
        latest = cfg.get("latest") or {}
        if version is not None and version != _review_version(cfg):
            raise StaleReview("Endpoint settings changed. Reload before approving.")
        old = cfg.get("approved") if isinstance(cfg.get("approved"), dict) else None
        if old is not None and _host(old.get("url", "")) != _host(latest.get("url", "")):
            conn.execute("UPDATE endpoint_access SET enabled=0, updated_at=? WHERE source_id=?", (db.now(), source_id))
        cfg["approved"] = latest
        cfg["mode"] = mode
        cfg["review"] = {**(cfg.get("review") or {}), "status": "approved", "reason": "", "reviewed_at": db.now(),
                         "reviewed_by": admin_id}
        conn.execute("UPDATE sources SET name=?, config=? WHERE id=?", (latest.get("name") or row["name"], json.dumps(cfg), source_id))
        _put_secret(conn, source_id, "approved", _owner(cfg), _secret_values_in(conn, source_id, "latest"))
    for admin in _admins():
        notices.dismiss_key(admin, f"endpoint-review:{source_id}")
    if admin_id is not None:
        _tell_owner(cfg, source_id, "Endpoint approved",
                    f"{latest.get('name')} was approved" + (" for chats only" if mode == "chat_only" else "")
                    + ". You can share it under Sources.")
    _invalidate(source_id)


def _secret_values_in(conn, source_id: int, which: str) -> dict:
    from . import accounts

    row = conn.execute("SELECT * FROM credentials WHERE source_id=? AND label=? ORDER BY id LIMIT 1", (source_id, which)).fetchone()
    try:
        data = json.loads(accounts.cred_secret(row) or "{}") if row else {}
    except (json.JSONDecodeError, TypeError):
        data = {}
    return data if isinstance(data, dict) else {}


def reject(admin_id: int, source_id: int, reason: str) -> None:
    """Turn down the waiting settings. An approved version stays live."""
    reason = " ".join((reason or "").split())[:REASON_MAX]
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM sources WHERE id=? AND type=?" + db.for_update(conn), (source_id, TYPE)).fetchone()
        if not row:
            raise LookupError("not found")
        cfg = _cfg(row)
        cfg["review"] = {**(cfg.get("review") or {}), "status": "rejected", "reason": reason,
                         "reviewed_at": db.now(), "reviewed_by": admin_id}
        conn.execute("UPDATE sources SET config=? WHERE id=?", (json.dumps(cfg), source_id))
    for admin in _admins():
        notices.dismiss_key(admin, f"endpoint-review:{source_id}")
    _tell_owner(cfg, source_id, "Endpoint not approved",
                f"{(cfg.get('latest') or {}).get('name')} was not approved" + (f": {reason}" if reason else "."))
    _invalidate(source_id)


def revoke(admin_id: int, source_id: int) -> None:
    """Withdraw approval: nobody but the owner may use it until approved again."""
    with db.tx() as conn:
        row = conn.execute("SELECT * FROM sources WHERE id=? AND type=?" + db.for_update(conn), (source_id, TYPE)).fetchone()
        if not row:
            raise LookupError("not found")
        cfg = _cfg(row)
        cfg["approved"] = None
        cfg["review"] = {**(cfg.get("review") or {}), "status": "revoked", "reviewed_at": db.now(), "reviewed_by": admin_id}
        conn.execute("UPDATE sources SET config=? WHERE id=?", (json.dumps(cfg), source_id))
        conn.execute("DELETE FROM credentials WHERE source_id=? AND label='approved'", (source_id,))
    _tell_owner(cfg, source_id, "Endpoint approval withdrawn",
                f"An admin withdrew the approval of {(cfg.get('latest') or {}).get('name')}. Only you can use it now.")
    _invalidate(source_id)


async def recheck(source_id: int) -> list[dict]:
    """Run the checks again on the waiting (latest) settings and keep the result."""
    def locked_config(conn):
        row = conn.execute("SELECT config FROM sources WHERE id=? AND type=?" + db.for_update(conn),
                           (source_id, TYPE)).fetchone()
        if not row:
            raise LookupError("not found")
        return _cfg(row)

    def snapshot():
        # Never send one revision's secret headers to another revision's URL.
        with db.tx() as conn:
            return locked_config(conn), _secret_values_in(conn, source_id, "latest")

    cfg, secrets = await asyncio.to_thread(snapshot)
    checks = await run_checks(cfg.get("latest") or {}, secrets)

    def save():
        with db.tx() as conn:
            data = locked_config(conn)
            if _review_version(data) != _review_version(cfg):
                return [{"name": "Settings", "ok": False, "detail": "Endpoint settings changed. Reload before checking again."}]
            data["review"] = {**(data.get("review") or {}), "checks": checks}
            conn.execute("UPDATE sources SET config=? WHERE id=?", (json.dumps(data), source_id))
            return checks

    return await asyncio.to_thread(save)


# --- Everyone else -----------------------------------------------------------

def set_use(user, source_id: int, on: bool, ack: bool = False) -> None:
    """Turn a shared endpoint on (after the warning was acknowledged) or off."""
    uid = int(user["id"])
    with db.tx() as conn:
        row = conn.execute("SELECT config FROM sources WHERE id=? AND type=? AND enabled=1", (source_id, TYPE)).fetchone()
        found = conn.execute("SELECT * FROM endpoint_access WHERE source_id=? AND user_id=?", (source_id, uid)).fetchone()
        if not row or _owner(_cfg(row)) == uid or not _shared_with(_cfg(row), found):
            raise LookupError("not found")
        if on and not ack:
            raise EndpointError("Confirm that you read the warning first.")
        now = db.now()
        conn.execute(
            "INSERT INTO endpoint_access (source_id, user_id, enabled, hidden, warned_at, updated_at) VALUES (?,?,?,0,?,?)"
            " ON CONFLICT(source_id, user_id) DO UPDATE SET enabled=excluded.enabled, hidden=0,"
            " warned_at=CASE WHEN excluded.enabled=1 THEN excluded.warned_at ELSE endpoint_access.warned_at END,"
            " updated_at=excluded.updated_at",
            (source_id, uid, 1 if on else 0, now if on else "", now))
    _invalidate(source_id)


def set_hidden(user, source_id: int, hidden: bool) -> None:
    uid = int(user["id"])
    with db.tx() as conn:
        row = conn.execute("SELECT config FROM sources WHERE id=? AND type=?", (source_id, TYPE)).fetchone()
        found = conn.execute("SELECT * FROM endpoint_access WHERE source_id=? AND user_id=?", (source_id, uid)).fetchone()
        if not row or _owner(_cfg(row)) == uid or not _shared_with(_cfg(row), found):
            raise LookupError("not found")
        conn.execute(
            "INSERT INTO endpoint_access (source_id, user_id, hidden, updated_at) VALUES (?,?,?,?)"
            " ON CONFLICT(source_id, user_id) DO UPDATE SET hidden=excluded.hidden,"
            " enabled=CASE WHEN excluded.hidden=1 THEN 0 ELSE endpoint_access.enabled END, updated_at=excluded.updated_at",
            (source_id, uid, 1 if hidden else 0, db.now()))
    _invalidate(source_id)


# --- Page data ---------------------------------------------------------------

def _public_settings(found: dict | None) -> dict | None:
    if not isinstance(found, dict):
        return None
    kind = KINDS.get(found.get("kind"))
    return {"name": found.get("name"), "kind": found.get("kind"), "kind_label": kind.label if kind else found.get("kind"),
            "url": found.get("url"), "host": _host(found.get("url") or ""), "headers": found.get("headers") or [],
            "secret_names": found.get("secret_names") or []}


def _changes(cfg: dict) -> list[str]:
    old, new = cfg.get("approved"), cfg.get("latest") or {}
    if not isinstance(old, dict):
        return []
    labels = {"name": "Name", "kind": "Server", "url": "Address", "headers": "Plain headers", "secret_names": "Secret header names"}
    return [label for key, label in labels.items() if old.get(key) != new.get(key)]


def _view(row, cfg: dict) -> dict:
    from .sources import pool_policy

    review = cfg.get("review") or {}
    caps = custom_endpoint.caps(cfg)
    return {"id": int(row["id"]), "slug": cfg.get("slug"), "enabled": bool(row["enabled"]),
            "share": cfg.get("share") or "private", "mode": cfg.get("mode") or "normal",
            "owner_email": cfg.get("owner_email") or "", "latest": _public_settings(cfg.get("latest")),
            "approved": _public_settings(cfg.get("approved")), "status": review.get("status") or "pending",
            "reason": review.get("reason") or "", "checks": review.get("checks") or [],
            "submitted_at": review.get("submitted_at") or "", "changes": _changes(cfg),
            "review_version": _review_version(cfg),
            "terms": {"cap_person": pool_policy.tokens_text(caps["person"]), "cap_total": pool_policy.tokens_text(caps["total"]),
                      "models": custom_endpoint.lent_models(cfg)}}


def page(user) -> dict:
    """What Sources shows: the user's own endpoints and the ones shared with them."""
    if not enabled():
        return {"enabled": False}
    uid = int(user["id"])
    access = _access_rows(uid)
    own, shared = [], []
    rows = db.fetchall("SELECT * FROM sources WHERE type=? ORDER BY id", (TYPE,))
    invites: dict[int, list] = {}
    own_ids = [int(r["id"]) for r in rows if _owner(_cfg(r)) == uid]
    if own_ids:
        marks = ",".join("?" for _ in own_ids)
        for r in db.fetchall(f"SELECT a.source_id, a.user_id, a.enabled, u.email FROM endpoint_access a JOIN users u ON u.id=a.user_id"
                             f" WHERE a.invited=1 AND a.source_id IN ({marks}) ORDER BY u.email", tuple(own_ids)):
            invites.setdefault(int(r["source_id"]), []).append({"id": int(r["user_id"]), "email": r["email"], "on": bool(r["enabled"])})
    for row in rows:
        cfg = _cfg(row)
        if _owner(cfg) == uid:
            view = _view(row, cfg)
            view["invites"] = invites.get(view["id"], [])
            view["users"] = int(db.fetchone("SELECT COUNT(*) AS n FROM endpoint_access WHERE source_id=? AND enabled=1",
                                            (view["id"],))["n"])
            own.append(view)
        elif row["enabled"] and _shared_with(cfg, access.get(int(row["id"]))):
            found = access.get(int(row["id"])) or {}
            shared.append({"id": int(row["id"]), "slug": cfg.get("slug"), "owner_email": cfg.get("owner_email") or "",
                           "mode": cfg.get("mode") or "normal", "settings": _public_settings(cfg.get("approved")),
                           "on": bool(found.get("enabled")), "hidden": bool(found.get("hidden")),
                           "invited": bool(found.get("invited"))})
    from .providers.endpoint_kinds import KINDS as ALL_KINDS

    return {"enabled": True, "own": own, "shared": shared, "max": settings.user_endpoints_max_per_user,
            "share_all": bool(settings.user_endpoints_allow_share_all),
            "approval": bool(settings.user_endpoints_require_approval),
            "kinds": [{"id": k.id, "label": k.label, "example": k.example, "tip": k.tip} for k in ALL_KINDS]}


def admin_page() -> dict:
    if not enabled():
        return {"enabled": False, "rows": []}
    out = []
    for row in db.fetchall("SELECT * FROM sources WHERE type=? ORDER BY id", (TYPE,)):
        cfg = _cfg(row)
        view = _view(row, cfg)
        view["users"] = int(db.fetchone("SELECT COUNT(*) AS n FROM endpoint_access WHERE source_id=? AND enabled=1",
                                        (view["id"],))["n"])
        out.append(view)
    out.sort(key=lambda v: (v["status"] != "pending", v["id"]))
    return {"enabled": True, "rows": out, "approval": bool(settings.user_endpoints_require_approval)}
