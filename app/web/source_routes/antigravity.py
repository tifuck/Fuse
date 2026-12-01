"""Antigravity pool routes: browser PKCE sign-in, complete, cancel and revoke."""
from __future__ import annotations

import asyncio
import time
from fastapi import APIRouter, Form, Request
from fastapi.responses import RedirectResponse

from ...config import settings
from ...providers import logins
from ...security import limiter
from ...sources import antigravity as antigravity_mod, invalidate_model_cache
from ..deps import _pool_flash, require_user
from .sign_in import revoke

router = APIRouter()


@router.post("/sources/antigravity/start")
@router.post("/pool/antigravity/start")
async def antigravity_start(request: Request):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return redir
    if not limiter.allow(f"antigravity-start:{user['id']}", 5, 60):
        _pool_flash[user["id"]] = ("err", "Too many attempts. Try again in a minute.", "antigravity")
        return RedirectResponse("/sources", status_code=303)
    if not settings.antigravity_client_secret:
        _pool_flash[user["id"]] = (
            "err",
            "Antigravity OAuth is not configured: set ANTIGRAVITY_CLIENT_SECRET in config.env.",
            "antigravity",
        )
        return RedirectResponse("/sources", status_code=303)
    data = antigravity_mod.start_login()
    if not data.get("auth_url") or not data.get("verifier") or not data.get("state"):
        _pool_flash[user["id"]] = ("err", "Antigravity sign-in could not be prepared. Try again shortly.", "antigravity")
        return RedirectResponse("/sources", status_code=303)
    data["_started"] = time.time()
    data["user_id"] = user["id"]
    logins.put(user["id"], "antigravity", data)
    return RedirectResponse("/sources", status_code=303)


@router.post("/sources/antigravity/complete")
@router.post("/pool/antigravity/complete")
async def antigravity_complete(request: Request, code: str = Form("")):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return redir
    pending = logins.get(user["id"], "antigravity")
    if not pending:
        _pool_flash[user["id"]] = ("err", "Antigravity sign-in expired. Start again.", "antigravity")
        return RedirectResponse("/sources", status_code=303)
    cred_id, err = await antigravity_mod.complete_login(
        code,
        str(pending.get("verifier") or ""),
        str(pending.get("state") or ""),
        user["id"],
    )
    if err or not cred_id:
        _pool_flash[user["id"]] = ("err", err or "Could not link this Antigravity account.", "antigravity")
        return RedirectResponse("/sources", status_code=303)
    logins.drop(user["id"], "antigravity")
    invalidate_model_cache("antigravity")
    _pool_flash[user["id"]] = ("ok", "Antigravity account added to the pool.", "antigravity")
    return RedirectResponse("/sources", status_code=303)


@router.post("/sources/antigravity/cancel")
@router.post("/pool/antigravity/cancel")
async def antigravity_cancel(request: Request):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return redir
    logins.drop(user["id"], "antigravity")
    return RedirectResponse("/sources", status_code=303)


@router.post("/sources/antigravity/{cred_id}/revoke")
@router.post("/pool/antigravity/{cred_id}/revoke")
async def antigravity_revoke(request: Request, cred_id: int):
    return await revoke(request, "antigravity", cred_id, auth=require_user)
