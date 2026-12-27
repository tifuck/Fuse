"""Link a RouterPlus inference key with a browser PKCE round trip."""
from __future__ import annotations

import asyncio
import secrets
from urllib.parse import urlsplit

from fastapi import APIRouter, Form, Request
from fastapi.responses import JSONResponse, RedirectResponse

from ...config import settings
from ...providers import logins
from ...security import limiter
from ...sources import routerplus
from ..deps import _pool_flash, require_user
from . import keys

router = APIRouter()
_BACK = "/sources#pool-routerplus"


def redirect_uri(request: Request) -> str:
    # The desktop shell opens external links in a different browser session.
    if "FuseDesktop/" in request.headers.get("user-agent", ""):
        return ""
    base = (settings.public_base_url or str(request.base_url)).rstrip("/")
    try:
        url = urlsplit(base)
        if not url.hostname or url.username is not None or url.query or url.fragment or "\\" in base:
            return ""
        if url.scheme == "https" or (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1")):
            return base + "/sources/routerplus/callback"
    except ValueError:
        pass
    return ""


@router.post("/sources/routerplus/start")
async def routerplus_start(request: Request, pass_tier: str = Form("")):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return redir
    uid = user["id"]
    uri = redirect_uri(request)
    if not limiter.allow(f"routerplus-start:{uid}", 5, 60):
        error = "Too many attempts. Try again in a minute."
    elif not keys.enabled("routerplus"):
        error = "RouterPlus is turned off on this server."
    elif not uri:
        error = "Open Fuse over HTTPS in a browser or use a RouterPlus API key."
    elif pass_tier and pass_tier not in routerplus.PASS_TIERS:
        error = "Unknown RouterPlus Pass tier."
    else:
        data = routerplus.start_login(uri)
        logins.put(uid, "routerplus", {**data, "sid": request.session["sid"], "pass_tier": pass_tier})
        return JSONResponse({"url": data["auth_url"]}, headers={"Cache-Control": "no-store"})
    _pool_flash[uid] = ("err", error, "routerplus")
    return JSONResponse({"url": _BACK})


@router.get("/sources/routerplus/callback")
async def routerplus_callback(request: Request):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return RedirectResponse("/login", status_code=303)
    uid = user["id"]
    pending = logins.get(uid, "routerplus")
    state = request.query_params.get("state", "")
    code = request.query_params.get("code", "").strip()
    if (not pending or pending["sid"] != request.session["sid"] or not state.isascii()
            or not secrets.compare_digest(pending["state"], state)):
        error = "RouterPlus sign-in expired or did not match this session. Start again."
    elif not keys.enabled("routerplus"):
        error = "RouterPlus is turned off on this server."
    elif request.query_params.get("error") or not code or len(code) > 4096:
        logins.claim(uid, "routerplus", pending)
        error = "RouterPlus sign-in was cancelled or returned no valid code."
    else:
        try:
            key = await routerplus.exchange_code(code, pending)
        except ValueError as exc:
            error = str(exc)
        else:
            return await keys.save_personal_key(uid, "routerplus", key, label="RouterPlus (OAuth)",
                                                pass_tier=pending["pass_tier"], login=pending)
    _pool_flash[uid] = ("err", error, "routerplus")
    return RedirectResponse(_BACK, status_code=303)
