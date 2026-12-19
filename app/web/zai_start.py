"""The Z.ai Start Plan walkthrough (/zai/start): link a Z.ai account, solve
the captcha, claim the free tokens, see the balance (app/zai_start.py).

The page loads Aliyun's captcha, so it sends its own CSP: the global one
plus Aliyun's script, style, image and API hosts. Everything else answers
JSON to static/zai-start.js.
"""
from __future__ import annotations

import asyncio
import json
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import zai_start
from ..providers import logins
from ..security import limiter
from ..sources import zcode
from .deps import _chat_auth, _json_object, logger, render, require_user

router = APIRouter()

# The global CSP (security.py) plus what Aliyun's captcha loads: its SDK and
# dynamic scripts (alicdn), styles, puzzle images, data: fonts and images it
# fetches, and its API hosts (aliyuncs).
CSP = (
    "default-src 'self'; "
    "script-src 'self' 'inline-speculation-rules' https://o.alicdn.com https://g.alicdn.com https://x.alicdn.com; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://g.alicdn.com; "
    "font-src 'self' data: https://fonts.gstatic.com; "
    "img-src 'self' data: blob: https://*.aliyuncs.com https://*.alicdn.com; "
    "connect-src 'self' data: https://*.aliyuncs.com; "
    "frame-src https://*.aliyuncs.com; "
    "worker-src blob:; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)
_PLAN_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")


def _off() -> JSONResponse:
    return JSONResponse({"error": "The Z.ai Start Plan is turned off on this server."}, status_code=404)


@router.get("/zai/start")
async def page(request: Request):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return redir
    plan = request.query_params.get("plan") or ""
    data = await zai_start.state(user["id"]) if zai_start.enabled() else {"enabled": False}
    data["focus"] = plan if _PLAN_ID.fullmatch(plan) else None
    resp = render(request, "zai_start.html", user, start_json=json.dumps(data))
    resp.headers["Content-Security-Policy"] = CSP
    return resp


@router.get("/zai/start/state")
async def state(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not zai_start.enabled():
        return _off()
    return JSONResponse(await zai_start.state(user["id"]))


@router.post("/zai/start/link")
async def link_start(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not zai_start.enabled():
        return _off()
    if not limiter.allow(f"zai-start-link:{user['id']}", 6, 60):
        return JSONResponse({"error": "Too many sign-in attempts. Wait a minute and try again."}, status_code=429)
    try:
        flow = await zcode.start_flow(user["id"])
    except zcode.ZCodeError as exc:
        logger.warning("Could not start the Z.ai sign-in: %s", exc)
        return JSONResponse({"error": "Could not start the Z.ai sign-in. Try again shortly."}, status_code=502)
    data = await asyncio.to_thread(logins.put, user["id"], zai_start.PROVIDER, {**flow, "_started": time.time()})
    return JSONResponse({"authorize_url": flow["authorize_url"], "interval": max(2, int(flow["interval"])),
                         "expires_in": int(flow["expires_at"] - time.time()), "attempt": data["_login"]})


def _replaced() -> JSONResponse:
    return JSONResponse({"error": "That sign-in was cancelled or replaced."}, status_code=409)


@router.post("/zai/start/link/poll")
async def link_poll(request: Request):
    """{"ok": true, "email"} once linked, {"pending": true, "retry_after"} while
    waiting, {"error"} when the sign-in failed, expired or was replaced."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    pending = await asyncio.to_thread(logins.get, user["id"], zai_start.PROVIDER)
    if not pending:
        return JSONResponse({"error": "The sign-in expired. Start it again."}, status_code=410)
    if not limiter.allow(f"zai-start-poll:{user['id']}", 30, 60):
        return JSONResponse({"pending": True, "error": "Too many checks; slowing down.", "retry_after": 10}, status_code=429)
    attempt = (await _json_object(request)).get("attempt")
    if not attempt or attempt != pending.get("_login"):
        return _replaced()
    interval = max(2, int(pending.get("interval") or 2))
    if float(pending.get("expires_at") or 0) < time.time():
        if not await asyncio.to_thread(logins.claim, user["id"], zai_start.PROVIDER, pending):
            return _replaced()
        return JSONResponse({"error": "The sign-in expired. Start it again."}, status_code=410)
    result = await zcode.poll_flow(user["id"], pending["flow_id"], pending["poll_token"])
    if result["status"] == "pending":
        return JSONResponse({"pending": True, "retry_after": interval})
    if not await asyncio.to_thread(logins.claim, user["id"], zai_start.PROVIDER, pending):
        return _replaced()
    if result["status"] != "ready":
        return JSONResponse({"error": result.get("error") or "Z.ai did not finish the sign-in."}, status_code=400)
    await asyncio.to_thread(zai_start.save_link, user["id"], result)
    await zai_start.discover(user["id"], force=True)
    await zai_start.refresh_balance(user["id"], force=True)
    return JSONResponse({"ok": True, "email": result.get("email") or result.get("name") or ""})


@router.post("/zai/start/link/cancel")
async def link_cancel(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    attempt = (await _json_object(request)).get("attempt")
    if not isinstance(attempt, str) or not attempt:
        return _replaced()
    if not await asyncio.to_thread(logins.claim, user["id"], zai_start.PROVIDER, {"_login": attempt}):
        return _replaced()
    return JSONResponse({"ok": True})


@router.post("/zai/start/unlink")
async def unlink(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    await asyncio.to_thread(zai_start.unlink, user["id"])
    return JSONResponse({"ok": True})


@router.post("/zai/start/claim")
async def claim(request: Request):
    """Body {plan_id, captcha, linked_at}: the proof and the sign-in the page showed."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not zai_start.enabled():
        return _off()
    raw = await _json_object(request)
    plan_id = raw.get("plan_id")
    proof = raw.get("captcha")
    if not isinstance(plan_id, str) or not _PLAN_ID.fullmatch(plan_id):
        return JSONResponse({"error": "Unknown plan."}, status_code=422)
    if not isinstance(proof, str) or not proof.strip() or len(proof) > 8192:
        return JSONResponse({"error": "Solve the security check first."}, status_code=422)
    if not limiter.allow(f"zai-start-claim:{user['id']}", 6, 60):
        return JSONResponse({"error": "Too many claim attempts. Wait a minute and try again."}, status_code=429)
    result = await zai_start.claim(user["id"], plan_id, proof.strip(), linked_at=raw.get("linked_at"))
    result["balance"] = zai_start._public_balance(result.get("balance"))
    return JSONResponse(result)


@router.post("/zai/start/balance")
async def balance(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"zai-start-balance:{user['id']}", 12, 60):
        return JSONResponse({"error": "Too many refreshes."}, status_code=429)
    snapshot = await zai_start.refresh_balance(user["id"], force=True)
    return JSONResponse({"balance": zai_start._public_balance(snapshot)})
