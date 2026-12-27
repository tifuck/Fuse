"""The user-facing /sources page: every provider's pooled-account board
plus the per-user shared-pool preference toggle."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from ... import accounts, db, stats
from ... import endpoints as endpoints_mod
from ...security import safe_verify_url
from ...sources import grok as grok_mod
from ...sources import chatgpt as chatgpt_mod
from ...sources import devin as devin_mod
from ...sources import openrouter as openrouter_mod
from ...sources import explabs as explabs_mod
from ...sources import keyed as keyed_mod, routerplus
from ...providers import directory
from ...sources import kimi as kimi_mod
from ...sources import mimo as mimo_mod
from ...sources import antigravity as antigravity_mod
from ...sources import claude as claude_mod
from ...sources import cursor as cursor_mod
from ...sources import nanogpt as nanogpt_mod
from ...sources import refuseless as refuseless_mod
from ...sources import zai as zai_mod
from ...sources.grok import ensure_grok_source, grok_access_state, is_held
from ...sources.pool_pick import CHATGPT_FREE_PLANS, chatgpt_plan_type, chatgpt_usage_percent, grok_usage_percent
from ...sources import pool_badge, pool_policy
from ...providers import logins
from ..deps import _pool_flash, render, require_user
from .context import _pool_batch, _pool_card
from .nanogpt import _redirect_uri as _nanogpt_redirect_uri, model_rows as _nanogpt_model_rows
from .openrouter import _openrouter_model_rows
from .routerplus import redirect_uri as _routerplus_redirect_uri

router = APIRouter()

# The sharing dialog's names for the levels.
_SHARE_LABELS = {"platform": "Everyone on Fuse", "everyone": "Anyone with pool access",
                 "contributors": "People who share too", "picked": "People you pick", "private": "Nobody"}


def _terms_view(rule: dict, emails: dict[int, str]) -> dict:
    return {
        "share": rule["share"],
        "picked": [{"id": uid, "email": emails[uid]} for uid in rule["picked"] if uid in emails],
        "cap_person": pool_policy.tokens_text(rule["caps"]["person"]),
        "cap_total": pool_policy.tokens_text(rule["caps"]["total"]),
        "stop_at": rule["stop_at"] if rule["stop_at"] < 100 else "",
        "models": list(rule["models"]),
    }


def _lending_view(uid: int, kind: str) -> tuple[dict, dict[int, dict]]:
    """The pool-wide terms and each account's own, as the dialog fills them."""
    lending = pool_policy.user_lending(uid, kind)
    rules = [lending["rule"], *lending["accounts"].values()]
    ids = sorted({p for rule in rules for p in rule["picked"]})
    emails = {}
    if ids:
        marks = ",".join("?" for _ in ids)
        emails = {int(r["id"]): r["email"] for r in db.fetchall(f"SELECT id, email FROM users WHERE id IN ({marks})", tuple(ids))}
    return _terms_view(lending["rule"], emails), {cid: _terms_view(r, emails) for cid, r in lending["accounts"].items()}


def _pool_scope(user, kind: str, rows, ok: bool) -> tuple[dict, set[int], list]:
    """This user's sharing state for one pool and the accounts they are
    routed onto. The gauge counts exactly those, so it never includes an
    account the backend would not use for them; without access it previews
    what linking one would reach. The table lists them only once the user
    has access (plus their own; admins also see the rest)."""
    uid = user["id"]
    ui = pool_policy.ui_state(uid, kind)
    reachable = pool_policy.filter_credentials(rows, kind, uid, chosen=False)
    choice = pool_policy.account_choice(uid, kind)
    routable = [row for row in reachable if int(row["id"]) not in choice["skip"]]
    ids = {int(row["id"]) for row in reachable} if ok else set()
    used = {int(row["id"]) for row in routable}
    ui["reachable"] = ids
    ui["skip"] = choice["skip"]
    ui["primary"] = choice["primary"] if ok and choice["primary"] in used else None
    ui["n_mine"] = sum(1 for row in rows if row["donated_by"] == uid)
    ui["n_shared"] = sum(1 for row in routable if row["donated_by"] != uid)
    ui["contributor"] = pool_policy.contributes(uid, kind) if ui["pool_shared"] else False
    ui["share_label"] = _SHARE_LABELS[ui["share"]]
    ui["terms"], ui["rules"] = _lending_view(uid, kind)
    return ui, ids, routable


def _pool_account_visible(user, row, routable_ids: set[int]) -> bool:
    if row["donated_by"] == user["id"] or user["is_admin"]:
        return True
    return int(row["id"]) in routable_ids


def _pool_card_scope(card: dict, kind: str, row, user, routable_ids: set[int]) -> None:
    """Admin view: say why an account in the table is not in their routing."""
    card["routable"] = card["mine"] or int(row["id"]) in routable_ids
    card["share"] = "everyone" if card["mine"] else pool_policy.account_share(kind, row)


def _card_batch(user, rows, routable_ids: set[int]) -> dict:
    return _pool_batch(user, [row for row in rows if _pool_account_visible(user, row, routable_ids)])


def _fuse_fill(cards: list[dict]) -> None:
    peak = max((c["fuse"]["total_tokens"] for c in cards if c.get("fuse")), default=0)
    for card in cards:
        fuse = card.get("fuse")
        if not fuse:
            continue
        fuse["fill"] = min(100, round((fuse["total_tokens"] * 100) / peak)) if peak else 0


def _sort_mine_first(cards: list[dict]) -> list[dict]:
    cards.sort(key=lambda card: (0 if card.get("mine") else 1, int(card.get("id") or 0)))
    return cards


@router.get("/pool", response_class=HTMLResponse)
async def pool_redirect(request: Request):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return redir
    return RedirectResponse("/sources", status_code=303)


@router.get("/sources", response_class=HTMLResponse)
def user_sources(request: Request):
    # Plain def: FastAPI runs it in a worker thread. Hundreds of queries
    # (one board per pool) must not hold the event loop.
    user, redir = require_user(request)
    if redir:
        return redir
    sid = ensure_grok_source()
    rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (sid,),
    )
    access = grok_access_state(user["id"])
    grok_ui, grok_ids, grok_routable = _pool_scope(user, "grok", rows, access["ok"])
    visible = []
    batch = _card_batch(user, rows, grok_ids)
    for a in rows:
        if not _pool_account_visible(user, a, grok_ids):
            continue
        extra = accounts.cred_extra(a)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else None
        guard = extra.get("guard") if isinstance(extra.get("guard"), dict) else None
        held = is_held(a)
        authed = grok_mod.credential_is_authed(a, extra)
        subscribed = grok_mod.billing_has_subscription(billing if isinstance(billing, dict) else extra.get("billing"))
        card = _pool_card(user, a, kind="Grok", index=len(visible) + 1, extra=extra, batch=batch)
        _pool_card_scope(card, "grok", a, user, grok_ids)
        card.update(
            {
                "billing": stats.billing_view(billing, percent=grok_usage_percent(a, extra)),
                "held": held,
                "hold": stats.hold_view(a["pool_held_until"] if held else None, guard, a["last_usage_percent"]),
                "authed": authed,
                "subscribed": subscribed,
            }
        )
        visible.append(card)
    _sort_mine_first(visible)
    grok_pool = stats.grok_pool_meter(grok_routable, owner_id=user["id"])
    _fuse_fill(visible)
    pending = logins.get(user["id"], "grok", clamp=True)
    interval = 5
    verify = ""
    user_code = ""
    if pending:
        try:
            interval = max(3, min(int(pending.get("interval") or 5), 30))
        except (TypeError, ValueError):
            interval = 5
        verify = safe_verify_url(pending.get("verification_uri_complete") or "") or safe_verify_url(
            pending.get("verification_uri") or ""
        )
        user_code = str(pending.get("user_code") or "")[:32]

    chatgpt_sid = chatgpt_mod.ensure_chatgpt_source()
    chatgpt_rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (chatgpt_sid,),
    )
    chatgpt_access = chatgpt_mod.chatgpt_access_state(user["id"])
    chatgpt_ui, chatgpt_ids, chatgpt_routable = _pool_scope(user, "chatgpt", chatgpt_rows, chatgpt_access["ok"])
    chatgpt_visible = []
    batch = _card_batch(user, chatgpt_rows, chatgpt_ids)
    for a in chatgpt_rows:
        if not _pool_account_visible(user, a, chatgpt_ids):
            continue
        extra = accounts.cred_extra(a)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else None
        plan = chatgpt_plan_type(extra)
        card = _pool_card(user, a, kind="ChatGPT", index=len(chatgpt_visible) + 1, extra=extra, batch=batch)
        _pool_card_scope(card, "chatgpt", a, user, chatgpt_ids)
        card.update(
            {
                "authed": chatgpt_mod.credential_is_authed(a, extra),
                "billing": stats.billing_view(billing, percent=chatgpt_usage_percent(extra)),
                "free": plan in CHATGPT_FREE_PLANS,
            }
        )
        chatgpt_visible.append(card)
    _sort_mine_first(chatgpt_visible)
    chatgpt_paid_accounts = [a for a in chatgpt_visible if not a.get("free")]
    chatgpt_free_accounts = [a for a in chatgpt_visible if a.get("free")]
    chatgpt_own_failed = sum(1 for a in chatgpt_visible if a["mine"] and not a["authed"])
    chatgpt_paid_pool, chatgpt_free_pool = stats.chatgpt_pool_meters(
        chatgpt_routable
    )
    _fuse_fill(chatgpt_visible)
    chatgpt_pending = logins.get(user["id"], "chatgpt", clamp=True)
    chatgpt_interval = 5
    chatgpt_code = ""
    if chatgpt_pending:
        try:
            chatgpt_interval = max(3, min(int(chatgpt_pending.get("interval") or 5), 30))
        except (TypeError, ValueError):
            chatgpt_interval = 5
        chatgpt_code = str(chatgpt_pending.get("user_code") or "")[:32]

    zai_sid = zai_mod.ensure_zai_source()
    zai_rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (zai_sid,),
    )
    zai_access = zai_mod.zai_access_state(user["id"])
    zai_ui, zai_ids, zai_routable = _pool_scope(user, "zai", zai_rows, zai_access["ok"])
    zai_visible = []
    batch = _card_batch(user, zai_rows, zai_ids)
    for a in zai_rows:
        if not _pool_account_visible(user, a, zai_ids):
            continue
        extra = accounts.cred_extra(a)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else None
        guard = extra.get("guard") if isinstance(extra.get("guard"), dict) else None
        held = zai_mod.is_held(a)
        authed = zai_mod.credential_is_authed(a, extra)
        subscribed = zai_mod.billing_has_subscription(billing if isinstance(billing, dict) else extra.get("billing"))
        card = _pool_card(user, a, kind="Z.AI", index=len(zai_visible) + 1, extra=extra, batch=batch)
        _pool_card_scope(card, "zai", a, user, zai_ids)
        card.update(
            {
                "billing": stats.billing_view(billing, last_percent=a["last_usage_percent"]),
                "held": held,
                "hold": stats.hold_view(a["pool_held_until"] if held else None, guard, a["last_usage_percent"]),
                "authed": authed,
                "subscribed": subscribed,
                "region": extra.get("region") or "global",
            }
        )
        zai_visible.append(card)
    _sort_mine_first(zai_visible)
    zai_pool = stats.zai_pool_meter(zai_routable, owner_id=user["id"])
    _fuse_fill(zai_visible)

    devin_sid = devin_mod.ensure_devin_source()
    devin_rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (devin_sid,),
    )
    devin_access = devin_mod.devin_access_state(user["id"])
    devin_ui, devin_ids, devin_routable = _pool_scope(user, "devin", devin_rows, devin_access["ok"])
    devin_visible = []
    batch = _card_batch(user, devin_rows, devin_ids)
    for a in devin_rows:
        if not _pool_account_visible(user, a, devin_ids):
            continue
        extra = accounts.cred_extra(a)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else None
        card = _pool_card(user, a, kind="Devin", index=len(devin_visible) + 1, extra=extra, batch=batch)
        _pool_card_scope(card, "devin", a, user, devin_ids)
        card.update(
            {
                "authed": devin_mod.credential_is_authed(a, extra),
                "subscribed": devin_mod.billing_has_subscription(
                    billing if isinstance(billing, dict) else extra.get("billing")
                ),
                "billing": stats.billing_view(billing),
            }
        )
        devin_visible.append(card)
    _sort_mine_first(devin_visible)
    devin_pool = stats.devin_pool_meter(devin_routable)
    _fuse_fill(devin_visible)

    kimi_sid = kimi_mod.ensure_kimi_source()
    kimi_rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (kimi_sid,),
    )
    kimi_access = kimi_mod.kimi_access_state(user["id"])
    kimi_ui, kimi_ids, kimi_routable = _pool_scope(user, "kimi", kimi_rows, kimi_access["ok"])
    kimi_visible = []
    batch = _card_batch(user, kimi_rows, kimi_ids)
    for a in kimi_rows:
        if not _pool_account_visible(user, a, kimi_ids):
            continue
        extra = accounts.cred_extra(a)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else None
        guard = extra.get("guard") if isinstance(extra.get("guard"), dict) else None
        held = kimi_mod.is_held(a)
        authed = kimi_mod.credential_is_authed(a, extra)
        subscribed = kimi_mod.billing_has_subscription(billing if isinstance(billing, dict) else extra.get("billing"))
        card = _pool_card(user, a, kind="Kimi", index=len(kimi_visible) + 1, extra=extra, batch=batch)
        _pool_card_scope(card, "kimi", a, user, kimi_ids)
        card.update(
            {
                "billing": stats.billing_view(billing, last_percent=a["last_usage_percent"]),
                "held": held,
                "hold": stats.hold_view(a["pool_held_until"] if held else None, guard, a["last_usage_percent"]),
                "authed": authed,
                "subscribed": subscribed,
                "region": extra.get("region") or "global",
            }
        )
        kimi_visible.append(card)
    _sort_mine_first(kimi_visible)
    kimi_pool = stats.kimi_pool_meter(kimi_routable, owner_id=user["id"])
    _fuse_fill(kimi_visible)
    kimi_pending = logins.get(user["id"], "kimi", clamp=True)
    kimi_interval = 5
    kimi_verify = ""
    kimi_code = ""
    if kimi_pending:
        try:
            kimi_interval = max(3, min(int(kimi_pending.get("interval") or 5), 30))
        except (TypeError, ValueError):
            kimi_interval = 5
        kimi_verify = kimi_mod.device_verify_url(kimi_pending)
        kimi_code = str(kimi_pending.get("user_code") or "")[:32]

    mimo_sid = mimo_mod.ensure_mimo_source()
    mimo_rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (mimo_sid,),
    )
    mimo_access = mimo_mod.mimo_access_state(user["id"])
    mimo_ui, mimo_ids, mimo_routable = _pool_scope(user, "mimo", mimo_rows, mimo_access["ok"])
    mimo_visible = []
    batch = _card_batch(user, mimo_rows, mimo_ids)
    for a in mimo_rows:
        if not _pool_account_visible(user, a, mimo_ids):
            continue
        extra = accounts.cred_extra(a)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else None
        guard = extra.get("guard") if isinstance(extra.get("guard"), dict) else None
        held = mimo_mod.is_held(a)
        authed = mimo_mod.credential_is_authed(a, extra)
        subscribed = mimo_mod.billing_has_subscription(billing if isinstance(billing, dict) else extra.get("billing"))
        card = _pool_card(user, a, kind="Xiaomi", index=len(mimo_visible) + 1, extra=extra, batch=batch)
        _pool_card_scope(card, "mimo", a, user, mimo_ids)
        card.update(
            {
                "billing": stats.billing_view(billing, last_percent=a["last_usage_percent"]),
                "held": held,
                "hold": stats.hold_view(a["pool_held_until"] if held else None, guard, a["last_usage_percent"]),
                "authed": authed,
                "subscribed": subscribed,
                "region": extra.get("region") or "cn",
            }
        )
        mimo_visible.append(card)
    _sort_mine_first(mimo_visible)
    mimo_pool = stats.mimo_pool_meter(mimo_routable, owner_id=user["id"])
    _fuse_fill(mimo_visible)
    mimo_pending = logins.get(user["id"], "mimo")

    antigravity_sid = antigravity_mod.ensure_antigravity_source()
    antigravity_rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (antigravity_sid,),
    )
    antigravity_access = antigravity_mod.antigravity_access_state(user["id"])
    antigravity_ui, antigravity_ids, antigravity_routable = _pool_scope(
        user, "antigravity", antigravity_rows, antigravity_access["ok"]
    )
    antigravity_visible = []
    batch = _card_batch(user, antigravity_rows, antigravity_ids)
    for a in antigravity_rows:
        if not _pool_account_visible(user, a, antigravity_ids):
            continue
        extra = accounts.cred_extra(a)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else None
        guard = extra.get("guard") if isinstance(extra.get("guard"), dict) else None
        held = antigravity_mod.is_held(a)
        authed = antigravity_mod.credential_is_authed(a, extra)
        subscribed = antigravity_mod.billing_has_subscription(billing if isinstance(billing, dict) else extra.get("billing"))
        card = _pool_card(user, a, kind="Antigravity", index=len(antigravity_visible) + 1, extra=extra, batch=batch)
        _pool_card_scope(card, "antigravity", a, user, antigravity_ids)
        card.update(
            {
                "billing": stats.billing_view(billing, last_percent=a["last_usage_percent"]),
                "held": held,
                "hold": stats.hold_view(a["pool_held_until"] if held else None, guard, a["last_usage_percent"]),
                "authed": authed,
                "subscribed": subscribed,
            }
        )
        antigravity_visible.append(card)
    _sort_mine_first(antigravity_visible)
    antigravity_pool = stats.antigravity_pool_meter(antigravity_routable, owner_id=user["id"])
    _fuse_fill(antigravity_visible)
    antigravity_pending = logins.get(user["id"], "antigravity")

    claude_sid = claude_mod.ensure_claude_source()
    claude_rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (claude_sid,),
    )
    claude_access = claude_mod.claude_access_state(user["id"])
    claude_ui, claude_ids, claude_routable = _pool_scope(user, "claude", claude_rows, claude_access["ok"])
    claude_visible = []
    batch = _card_batch(user, claude_rows, claude_ids)
    for a in claude_rows:
        if not _pool_account_visible(user, a, claude_ids):
            continue
        extra = accounts.cred_extra(a)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else None
        guard = extra.get("guard") if isinstance(extra.get("guard"), dict) else None
        held = claude_mod.is_held(a)
        authed = claude_mod.credential_is_authed(a, extra)
        subscribed = claude_mod.billing_has_subscription(billing if isinstance(billing, dict) else extra.get("billing"))
        card = _pool_card(user, a, kind="Claude", index=len(claude_visible) + 1, extra=extra, batch=batch)
        _pool_card_scope(card, "claude", a, user, claude_ids)
        card.update(
            {
                "billing": stats.billing_view(billing, last_percent=a["last_usage_percent"]),
                "held": held,
                "hold": stats.hold_view(a["pool_held_until"] if held else None, guard, a["last_usage_percent"]),
                "authed": authed,
                "subscribed": subscribed,
            }
        )
        claude_visible.append(card)
    _sort_mine_first(claude_visible)
    claude_pool = stats.claude_pool_meter(claude_routable, owner_id=user["id"])
    _fuse_fill(claude_visible)
    claude_pending = logins.get(user["id"], "claude")

    cursor_sid = cursor_mod.ensure_cursor_source()
    cursor_rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (cursor_sid,),
    )
    cursor_access = cursor_mod.cursor_access_state(user["id"])
    cursor_ui, cursor_ids, cursor_routable = _pool_scope(user, "cursor", cursor_rows, cursor_access["ok"])
    cursor_visible = []
    batch = _card_batch(user, cursor_rows, cursor_ids)
    for a in cursor_rows:
        if not _pool_account_visible(user, a, cursor_ids):
            continue
        extra = accounts.cred_extra(a)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else None
        guard = extra.get("guard") if isinstance(extra.get("guard"), dict) else None
        held = cursor_mod.is_held(a)
        card = _pool_card(user, a, kind="Cursor", index=len(cursor_visible) + 1, extra=extra, batch=batch)
        _pool_card_scope(card, "cursor", a, user, cursor_ids)
        card.update(
            {
                "billing": stats.billing_view(billing, last_percent=a["last_usage_percent"]),
                "held": held,
                "hold": stats.hold_view(a["pool_held_until"] if held else None, guard, a["last_usage_percent"]),
                "authed": cursor_mod.credential_is_authed(a, extra),
                "subscribed": cursor_mod.billing_has_subscription(billing),
            }
        )
        cursor_visible.append(card)
    _sort_mine_first(cursor_visible)
    cursor_pool = stats.cursor_pool_meter(cursor_routable, owner_id=user["id"])
    _fuse_fill(cursor_visible)
    cursor_pending = logins.get(user["id"], "cursor", clamp=True)

    nanogpt_sid = nanogpt_mod.ensure_nanogpt_source()
    nanogpt_rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (nanogpt_sid,),
    )
    nanogpt_access = nanogpt_mod.nanogpt_access_state(user["id"])
    nanogpt_ui, nanogpt_ids, nanogpt_routable = _pool_scope(user, "nanogpt", nanogpt_rows, nanogpt_access["ok"])
    nanogpt_visible = []
    batch = _card_batch(user, nanogpt_rows, nanogpt_ids)
    for a in nanogpt_rows:
        if not _pool_account_visible(user, a, nanogpt_ids):
            continue
        extra = accounts.cred_extra(a)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        guard = extra.get("guard") if isinstance(extra.get("guard"), dict) else None
        held = nanogpt_mod.is_held(a)
        card = _pool_card(user, a, kind="NanoGPT", index=len(nanogpt_visible) + 1, extra=extra, batch=batch)
        _pool_card_scope(card, "nanogpt", a, user, nanogpt_ids)
        # The balance is the owner's business; everyone else sees quota only.
        shown = billing if card["show_billing"] else {k: v for k, v in billing.items() if k != "prepaid_cents"}
        card.update(
            {
                "billing": stats.billing_view(shown, last_percent=a["last_usage_percent"]),
                "held": held,
                "hold": stats.hold_view(a["pool_held_until"] if held else None, guard, a["last_usage_percent"]),
                "authed": nanogpt_mod.credential_is_authed(a, extra),
                "subscribed": nanogpt_mod.billing_has_subscription(billing),
                "owner_only": not nanogpt_mod.shareable(extra),
            }
        )
        nanogpt_visible.append(card)
    _sort_mine_first(nanogpt_visible)
    nanogpt_pool = stats.nanogpt_pool_meter(nanogpt_routable, owner_id=user["id"])
    _fuse_fill(nanogpt_visible)
    nanogpt_pending = logins.get(user["id"], "nanogpt", clamp=True)
    nanogpt_owner = nanogpt_mod.nanogpt_own_access(user["id"])["ok"]

    refuseless_sid = refuseless_mod.ensure_refuseless_source()
    refuseless_rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
        (refuseless_sid,),
    )
    refuseless_access = refuseless_mod.refuseless_access_state(user["id"])
    refuseless_ui, refuseless_ids, refuseless_routable = _pool_scope(
        user, "refuseless", refuseless_rows, refuseless_access["ok"]
    )
    refuseless_visible = []
    batch = _card_batch(user, refuseless_rows, refuseless_ids)
    for a in refuseless_rows:
        if not _pool_account_visible(user, a, refuseless_ids):
            continue
        extra = accounts.cred_extra(a)
        billing = extra.get("billing") if isinstance(extra.get("billing"), dict) else {}
        card = _pool_card(user, a, kind="Refuseless", index=len(refuseless_visible) + 1, extra=extra, batch=batch)
        _pool_card_scope(card, "refuseless", a, user, refuseless_ids)
        # A key's balance is its owner's business.
        shown = billing if card["show_billing"] else {k: v for k, v in billing.items() if k != "prepaid_cents"}
        card.update(
            {
                "billing": stats.billing_view(shown),
                "authed": refuseless_mod.credential_is_authed(a, extra),
                "subscribed": not refuseless_mod.out_of_credits(extra),
            }
        )
        refuseless_visible.append(card)
    _sort_mine_first(refuseless_visible)
    refuseless_pool = stats.refuseless_pool_meter(refuseless_routable, owner_id=user["id"])
    _fuse_fill(refuseless_visible)

    openrouter_sid = openrouter_mod.ensure_openrouter_source()
    or_access = openrouter_mod.openrouter_access_state(user["id"])
    or_owned = openrouter_mod.user_credential(user["id"], openrouter_sid)
    or_card = None
    if or_owned:
        cred, extra = or_owned
        info = extra.get("key_info") if isinstance(extra.get("key_info"), dict) else {}
        usage_usd = float(info.get("usage") or 0)
        remaining = info.get("limit_remaining")
        limit = info.get("limit")
        billing_raw = {
            "fetched_at": info.get("fetched_at") or "",
            "period_type": "Credits",
            "used_cents": int(round(usage_usd * 100)),
            "last_error": info.get("last_error") or "",
        }
        if remaining is not None:
            billing_raw["prepaid_cents"] = int(round(float(remaining) * 100))
        if remaining is not None and limit:
            try:
                lim = float(limit)
                if lim > 0:
                    billing_raw["credit_usage_percent"] = max(0.0, min(100.0, (1.0 - float(remaining) / lim) * 100.0))
            except (TypeError, ValueError):
                pass
        or_card = _pool_card(user, cred, kind="OpenRouter", index=1, extra=extra)
        or_card.update(
            {
                "authed": not bool(info.get("last_error")),
                "key_info": info,
                "free_tier": bool(info.get("is_free_tier")),
                "free_models": openrouter_mod.free_models_enabled(user["id"]),
                "paid_all": openrouter_mod.paid_models_pref(user["id"])["all"],
                "remaining": remaining,
                "usage": usage_usd,
                "billing": stats.billing_view(billing_raw),
            }
        )
        _fuse_fill([or_card])
    openrouter_models = _openrouter_model_rows(user["id"]) if or_card else []
    openrouter_privacy = openrouter_mod.provider_prefs(user["id"]) if or_card else {}
    explabs_sid = explabs_mod.ensure_explabs_source()
    explabs_access = explabs_mod.access_state(user["id"])
    explabs_owned = explabs_mod.user_credential(user["id"], explabs_sid)
    explabs_card = None
    if explabs_owned:
        explabs_card = {
            "id": explabs_owned["id"],
            "label": explabs_owned["label"] or "Experiential Labs key",
        }
    keyed = keyed_mod.directory(user["id"])
    panes = directory.panes(keyed)
    pane_of = {entry["id"]: pane["id"] for pane in panes for entry in pane["keys"]}
    model_lists = directory.model_lists(user["id"], panes)
    # What the sharing dialogs offer under "Models others may use".
    share_models = {ml["provider"]: [r["id"] for r in ml["rows"]] for lists in model_lists.values() for ml in lists}
    # NanoGPT draws its own list; only its plan-covered models are ever lent.
    share_models["nanogpt"] = [nanogpt_mod.public_id(mid) for mid, rec in
                               ((nanogpt_mod.cached_catalog() or {}).get("by_id") or {}).items() if rec.get("subscription")]
    flash = _pool_flash.pop(user["id"], None)
    if flash and len(flash) < 3:
        flash = (flash[0], flash[1], "zai")
    key_flash = flash if flash and flash[2] in pane_of else None
    return render(
        request,
        "sources.html",
        user,
        accounts=visible,
        endpoints=endpoints_mod.page(user),
        pending=pending,
        pending_interval=interval,
        pending_verify=verify,
        pending_code=user_code,
        is_admin=user["is_admin"],
        grok_ok=access["ok"],
        grok_reason=access["reason"],
        grok_pool=grok_pool,
        grok_ui=grok_ui,
        chatgpt_ui=chatgpt_ui,
        zai_ui=zai_ui,
        devin_ui=devin_ui,
        kimi_ui=kimi_ui,
        mimo_ui=mimo_ui,
        antigravity_ui=antigravity_ui,
        claude_ui=claude_ui,
        cursor_ui=cursor_ui,
        chatgpt_accounts=chatgpt_visible,
        chatgpt_paid_accounts=chatgpt_paid_accounts,
        chatgpt_free_accounts=chatgpt_free_accounts,
        chatgpt_paid_pool=chatgpt_paid_pool,
        chatgpt_free_pool=chatgpt_free_pool,
        chatgpt_pending=chatgpt_pending,
        chatgpt_interval=chatgpt_interval,
        chatgpt_code=chatgpt_code,
        chatgpt_device_url=chatgpt_mod._auth_base() + "/codex/device",
        chatgpt_ok=chatgpt_access["ok"],
        chatgpt_reason=chatgpt_access["reason"],
        chatgpt_own_failed=chatgpt_own_failed,
        zai_accounts=zai_visible,
        zai_ok=zai_access["ok"],
        zai_reason=zai_access["reason"],
        zai_pool=zai_pool,
        devin_accounts=devin_visible,
        devin_ok=devin_access["ok"],
        devin_reason=devin_access["reason"],
        devin_pool=devin_pool,
        kimi_accounts=kimi_visible,
        kimi_ok=kimi_access["ok"],
        kimi_reason=kimi_access["reason"],
        kimi_pool=kimi_pool,
        kimi_pending=kimi_pending,
        kimi_interval=kimi_interval,
        kimi_verify=kimi_verify,
        kimi_code=kimi_code,
        kimi_flash_kind=flash[0] if flash and flash[2] == "kimi" else "",
        kimi_flash_msg=flash[1] if flash and flash[2] == "kimi" else "",
        grok_flash_msg=flash[1] if flash and flash[2] == "grok" else "",
        chatgpt_flash_msg=flash[1] if flash and flash[2] == "chatgpt" else "",
        mimo_accounts=mimo_visible,
        mimo_ok=mimo_access["ok"],
        mimo_reason=mimo_access["reason"],
        mimo_pool=mimo_pool,
        mimo_pending=mimo_pending,
        mimo_auth_url=safe_verify_url((mimo_pending or {}).get("manual_url") or ""),
        mimo_flash_kind=flash[0] if flash and flash[2] == "mimo" else "",
        mimo_flash_msg=flash[1] if flash and flash[2] == "mimo" else "",
        antigravity_accounts=antigravity_visible,
        antigravity_ok=antigravity_access["ok"],
        antigravity_reason=antigravity_access["reason"],
        antigravity_pool=antigravity_pool,
        antigravity_pending=antigravity_pending,
        antigravity_auth_url=safe_verify_url((antigravity_pending or {}).get("auth_url") or ""),
        antigravity_flash_kind=flash[0] if flash and flash[2] == "antigravity" else "",
        antigravity_flash_msg=flash[1] if flash and flash[2] == "antigravity" else "",
        claude_accounts=claude_visible,
        claude_ok=claude_access["ok"],
        claude_reason=claude_access["reason"],
        claude_pool=claude_pool,
        claude_pending=claude_pending,
        claude_auth_url=safe_verify_url((claude_pending or {}).get("auth_url") or ""),
        claude_flash_kind=flash[0] if flash and flash[2] == "claude" else "",
        claude_flash_msg=flash[1] if flash and flash[2] == "claude" else "",
        cursor_accounts=cursor_visible,
        cursor_ok=cursor_access["ok"],
        cursor_reason=cursor_access["reason"],
        cursor_pool=cursor_pool,
        cursor_pending=cursor_pending,
        cursor_interval=(cursor_pending or {}).get("interval", 3),
        cursor_auth_url=safe_verify_url((cursor_pending or {}).get("auth_url") or ""),
        cursor_flash_kind=flash[0] if flash and flash[2] == "cursor" else "",
        cursor_flash_msg=flash[1] if flash and flash[2] == "cursor" else "",
        nanogpt_ui=nanogpt_ui,
        nanogpt_accounts=nanogpt_visible,
        nanogpt_ok=nanogpt_access["ok"],
        nanogpt_reason=nanogpt_access["reason"],
        nanogpt_pool=nanogpt_pool,
        nanogpt_pending=nanogpt_pending if (nanogpt_pending or {}).get("kind") == "device" else None,
        nanogpt_interval=(nanogpt_pending or {}).get("interval", 3),
        nanogpt_verify=safe_verify_url((nanogpt_pending or {}).get("verify") or ""),
        # The desktop app opens off-site pages in the system browser, whose
        # session never sees NanoGPT's redirect back: offer the device code there.
        nanogpt_oauth=bool(_nanogpt_redirect_uri(request)) and "FuseDesktop/" not in request.headers.get("user-agent", ""),
        nanogpt_owner=nanogpt_owner,
        nanogpt_models=_nanogpt_model_rows(user["id"]) if nanogpt_owner or nanogpt_access["ok"] else [],
        nanogpt_groups=directory.group_switches("nanogpt", user["id"]),
        nanogpt_routing=nanogpt_mod.model_prefs(user["id"])["routing"] if nanogpt_owner else {},
        openrouter_groups=directory.group_switches("openrouter", user["id"]),
        model_lists=model_lists,
        share_models=share_models,
        nanogpt_prefs=nanogpt_mod.model_prefs(user["id"]),
        nanogpt_flash_kind=flash[0] if flash and flash[2] == "nanogpt" else "",
        nanogpt_flash_msg=flash[1] if flash and flash[2] == "nanogpt" else "",
        refuseless_ui=refuseless_ui,
        refuseless_accounts=refuseless_visible,
        refuseless_ok=refuseless_access["ok"],
        refuseless_reason=refuseless_access["reason"],
        refuseless_pool=refuseless_pool,
        refuseless_models=len((refuseless_mod.cached_catalog() or {}).get("by_id") or {}),
        refuseless_flash_kind=flash[0] if flash and flash[2] == "refuseless" else "",
        refuseless_flash_msg=flash[1] if flash and flash[2] == "refuseless" else "",
        zai_flash=flash,
        pool_flash_kind=flash[0] if flash and flash[2] == "pool" else "",
        pool_flash_msg=flash[1] if flash and flash[2] == "pool" else "",
        zai_flash_kind=flash[0] if flash and flash[2] == "zai" else "",
        zai_flash_msg=flash[1] if flash and flash[2] == "zai" else "",
        devin_flash_kind=flash[0] if flash and flash[2] == "devin" else "",
        devin_flash_msg=flash[1] if flash and flash[2] == "devin" else "",
        devin_pending=logins.get(user["id"], "devin"),
        devin_auth_url=safe_verify_url((logins.get(user["id"], "devin") or {}).get("auth_url") or ""),
        explabs_access=explabs_access,
        explabs_account=explabs_card,
        explabs_flash_kind=flash[0] if flash and flash[2] == "explabs" else "",
        explabs_flash_msg=flash[1] if flash and flash[2] == "explabs" else "",
        openrouter_ok=or_access["ok"],
        openrouter_reason=or_access["reason"],
        openrouter_user_key=or_access["user_key"],
        openrouter_models=openrouter_models,
        openrouter_privacy=openrouter_privacy,
        openrouter_account=or_card,
        openrouter_flash_kind=flash[0] if flash and flash[2] == "openrouter" else "",
        openrouter_flash_msg=flash[1] if flash and flash[2] == "openrouter" else "",
        keyed=keyed,
        routerplus_oauth=bool(_routerplus_redirect_uri(request)),
        routerplus_passes=routerplus.pass_options(),
        panes=panes,
        groups=directory.GROUPS,
        keys_flash_kind=key_flash[0] if key_flash else "",
        keys_flash_msg=key_flash[1] if key_flash else "",
        keys_flash_provider=key_flash[2] if key_flash else "",
        keys_flash_pane=pane_of[key_flash[2]] if key_flash else "",
        flash_pane=pane_of.get(flash[2], flash[2]) if flash and flash[2] != "pool" else "",
    )


_SHARE_COPY = {
    "platform": "everyone on Fuse may use your accounts",
    "everyone": "anyone with access to the {label} pool may use your accounts",
    "contributors": "only people who also share {label} accounts may use yours",
    "picked": "only the people you picked may use your accounts",
    "private": "nobody else may use your accounts",
}


class _Refused(ValueError):
    """A sharing form the dialog should not have sent; its text is the notice."""


def _tokens(raw) -> int:
    try:
        return pool_policy.parse_tokens(raw)
    except ValueError as exc:
        raise _Refused(str(exc)) from None


def _stop_at(raw) -> int:
    text = str(raw or "").strip().removesuffix("%").strip()
    if not text:
        return 100
    if not text.isdigit() or not 1 <= int(text) <= 100:
        raise _Refused("Stop lending at a plan usage from 1 to 100%.")
    return int(text)


def _form_emails(form, field: str) -> list[str]:
    return list(dict.fromkeys(e.strip().lower() for e in form.getlist(field) if str(e).strip()))


def _form_rule(form, prefix: str, share: str, people: dict[str, int]) -> dict:
    """One scope's terms from the dialog: the pool-wide ones (prefix "") or
    one account's (rule_<id>_)."""
    picked = [people[e] for e in _form_emails(form, prefix + "picked") if e in people]
    if share == "picked" and not picked:
        raise _Refused("Add at least one person, or choose who else may use your accounts.")
    models = []
    if form.get(prefix + "models") == "some":
        models = list(dict.fromkeys(str(m).strip() for m in form.getlist(prefix + "model") if str(m).strip()))
        if not models:
            raise _Refused("Pick at least one model others may use, or let them use every model.")
    return {"share": share, "picked": picked, "models": models[: pool_policy.MAX_RULE_MODELS],
            "caps": {"person": _tokens(form.get(prefix + "cap_person")), "total": _tokens(form.get(prefix + "cap_total"))},
            "stop_at": _stop_at(form.get(prefix + "stop_at"))}


def _form_lending(uid: int, kind: str, form, share: str) -> tuple[dict, dict[int, dict]]:
    """The dialog's pool-wide terms and every account rule it lists."""
    own = {int(r["id"]) for r in db.fetchall("SELECT id FROM credentials WHERE source_id=? AND donated_by=?",
                                              (pool_policy.source_id(kind), uid))}
    listed = [cid for cid in _form_ids(str(form.get("rules_listed") or "").split(",")) if cid in own]
    custom = [cid for cid in listed if form.get(f"rule_{cid}") == "own"]
    emails = _form_emails(form, "picked") + [e for cid in custom for e in _form_emails(form, f"rule_{cid}_picked")]
    people: dict[str, int] = {}
    if emails:
        wanted = list(dict.fromkeys(emails))[: pool_policy.MAX_PICKED * (len(custom) + 1)]
        marks = ",".join("?" for _ in wanted)
        people = {r["email"].lower(): int(r["id"]) for r in db.fetchall(
            f"SELECT id, email FROM users WHERE LOWER(email) IN ({marks})", tuple(wanted)) if int(r["id"]) != uid}
        mine = str(db.fetchone("SELECT email FROM users WHERE id=?", (uid,))["email"]).lower()
        unknown = [e for e in wanted if e not in people and e != mine]
        if unknown:
            raise _Refused(f"Nobody signs in to Fuse as {unknown[0]}. Check the email, or remove it.")
    rule = _form_rule(form, "", share, people)
    rules = {}
    for cid in custom:
        prefix = f"rule_{cid}_"
        level = str(form.get(prefix + "share") or "")
        if level not in pool_policy.SHARE_LEVELS:
            raise _Refused("Choose who else may use each account with its own settings.")
        rules[cid] = _form_rule(form, prefix, level, people)
    # Accounts the dialog did not list (added since it rendered) keep their rule.
    kept = pool_policy.user_lending(uid, kind)["accounts"]
    rules.update({cid: r for cid, r in kept.items() if cid in own and cid not in listed})
    return rule, rules


def _prefs_reply(request: Request, user, kind: str, level: str, message: str, saved: bool | None = None):
    """The Sources form gets its page back with a notice; the chat's pool card
    (Accept: application/json) gets the notice and the saved settings."""
    if "application/json" not in (request.headers.get("accept") or ""):
        _pool_flash[user["id"]] = (level, message, "pool")
        return RedirectResponse(f"/sources#pool-{kind}", status_code=303)
    rows = db.fetchall("SELECT * FROM credentials WHERE source_id=? AND disabled=0 ORDER BY id",
                       (pool_policy.source_id(kind),))
    ids = [int(row["id"]) for row in pool_policy.filter_credentials(rows, kind, user["id"], chosen=False)]
    return JSONResponse({"ok": level == "ok" if saved is None else saved, "message": message, "prefs": pool_badge.prefs(user["id"], kind, ids)})


@router.post("/sources/pool/{kind}/prefs")
async def user_pool_prefs(request: Request, kind: str):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return redir
    if kind not in pool_policy.POOL_KIND_SET:
        raise HTTPException(404, "Unknown pool")
    label = pool_policy.POOL_LABELS[kind]
    if not pool_policy.admin_policy(kind)["pool_shared"]:
        return _prefs_reply(request, user, kind, "ok", f"{label} is limited to linked accounts site-wide.", saved=False)
    form = await request.form()
    share = str(form.get("share") or "")
    use = str(form.get("use") or "")
    if not share and "own_only" in form:
        # A page rendered before share/use existed posts the old switch.
        private = str(form.get("own_only")) in ("1", "on", "true")
        share, use = ("private", "mine") if private else ("everyone", "pool")
    if share not in pool_policy.SHARE_LEVELS or (use and use not in pool_policy.USE_MODES):
        raise HTTPException(400, "Unknown sharing choice")
    if form.get("terms") == "1":
        # The Sources dialog: every term it shows. The chat's pool card sends
        # share and use only, and keeps the terms as they are.
        try:
            rule, rules = await asyncio.to_thread(_form_lending, user["id"], kind, form, share)
        except _Refused as exc:
            return _prefs_reply(request, user, kind, "fault", f"{label}: {exc} Nothing was saved.")
        await asyncio.to_thread(pool_policy.set_lending, user["id"], kind, rule, rules)
    elif share == "picked" and not pool_policy.user_lending(user["id"], kind)["rule"]["picked"]:
        return _prefs_reply(request, user, kind, "fault",
                            f"{label}: pick people under Sharing on Sources first.", saved=False)
    pref = pool_policy.set_user_pref(user["id"], kind, share=share, use=use or None)
    eff = pool_policy.effective_pref(user["id"], kind)
    shared = _SHARE_COPY[pref["share"]].format(label=label)
    choice = pool_policy.account_choice(user["id"], kind)
    if form.get("reset_skip") == "1":
        # Skipping the last shared account can also hide the whole list.
        choice = pool_policy.set_account_choice(user["id"], kind, skip=[], primary=choice["primary"])
    elif "accounts_listed" in form:
        choice, refused = _save_account_choice(user["id"], kind, form)
        if refused:
            return _prefs_reply(request, user, kind, "fault", f"{label}: sharing saved, but {refused}")
    if eff["use"] == "mine":
        routing = "Your requests use only your accounts"
    elif choice["primary"] is not None:
        routing = "New conversations start on the account you picked, then fall back to your other accounts"
    else:
        routing = "Your requests use your accounts first, then accounts shared with you"
    left_out = len(choice["skip"])
    skipped = f" {left_out} account{'s' if left_out != 1 else ''} left out of your rotation." if left_out else ""
    return _prefs_reply(request, user, kind, "ok", f"{label}: {routing}; {shared}.{skipped}")


def _form_ids(values) -> set[int]:
    return {int(v) for v in map(str.strip, map(str, values)) if v.isascii() and v.isdigit()}


def _save_account_choice(uid: int, kind: str, form) -> tuple[dict, str]:
    """Apply the dialog's account list. Only the accounts the dialog listed
    change, so an account that appears after the page rendered stays in the
    rotation. Returns (choice, refusal message)."""
    listed = _form_ids(str(form.get("accounts_listed") or "").split(",")[: pool_policy.MAX_SKIP])
    checked = _form_ids(form.getlist("account")) & listed
    old = pool_policy.account_choice(uid, kind)
    skip = (set(old["skip"]) - listed) | (listed - checked)
    raw_primary = str(form.get("primary") or "")
    primary = int(raw_primary) if raw_primary.isascii() and raw_primary.isdigit() and int(raw_primary) in checked else None
    rows = db.fetchall(
        "SELECT * FROM credentials WHERE source_id=? AND disabled=0", (pool_policy.source_id(kind),)
    )
    reachable = {int(row["id"]) for row in pool_policy.filter_credentials(rows, kind, uid, chosen=False)}
    skip &= {int(row["id"]) for row in rows} | set(old["skip"])
    if reachable and not reachable - skip:
        return old, "keep at least one account in your rotation."
    if len(skip) > pool_policy.MAX_SKIP:
        return old, "too many accounts left out."
    return pool_policy.set_account_choice(uid, kind, skip=skip, primary=primary), ""
