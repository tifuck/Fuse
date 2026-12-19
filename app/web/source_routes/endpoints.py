"""User endpoints on Sources and in the admin queue (app/endpoints.py).
JSON in and out; every route answers 404 while USER_ENDPOINTS_ENABLED is off."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ... import endpoints
from ...security import limiter
from ...sources.endpoint_net import EndpointError
from ..deps import _json_object, require_admin, require_user

router = APIRouter()


def _answer(error: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": error}, status_code=status)


async def _caller(request: Request):
    """(user, None) or (None, the answer to send instead). Signed in first,
    so a stranger learns nothing about whether the feature is on."""
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return None, _answer("auth", 401)
    if not endpoints.enabled():
        return None, _answer("Not found", 404)
    return user, None


def _admin_gate(user, redir) -> JSONResponse | None:
    if redir:
        return _answer("auth", 401)
    if not endpoints.enabled():
        return _answer("Not found", 404)
    return None


async def _body(request: Request) -> dict:
    try:
        return await _json_object(request)
    except Exception:
        return {}


async def _run(fn, *args) -> JSONResponse | None:
    """Call a lifecycle function off the loop; None when it worked."""
    try:
        await asyncio.to_thread(fn, *args)
    except LookupError:
        return _answer("Not found", 404)
    except endpoints.StaleReview as exc:
        return _answer(str(exc), 409)
    except EndpointError as exc:
        return _answer(str(exc))
    return None


async def _parsed(user, body: dict, source_id: int | None):
    stored = {}
    if source_id is not None:
        stored = await asyncio.to_thread(endpoints.own_secrets, user, source_id)
    return endpoints.parse(body, stored)


@router.post("/sources/endpoints/check")
async def endpoint_check(request: Request):
    user, fail = await _caller(request)
    if fail:
        return fail
    if not limiter.allow(f"endpoint-check:{user['id']}", 8, 60):
        return _answer("Too many checks. Wait a minute.", 429)
    body = await _body(request)
    try:
        sid = int(body["id"]) if body.get("id") else None
        settings_, secrets = await _parsed(user, body, sid)
    except LookupError:
        return _answer("Not found", 404)
    except (EndpointError, ValueError, TypeError) as exc:
        return _answer(str(exc) if isinstance(exc, EndpointError) else "Invalid request.")
    checks = await endpoints.run_checks(settings_, secrets)
    return JSONResponse({"ok": endpoints.checks_pass(checks), "checks": checks})


async def _save(request: Request, source_id: int | None):
    user, fail = await _caller(request)
    if fail:
        return fail
    if not limiter.allow(f"endpoint-save:{user['id']}", 5, 60):
        return _answer("Too many attempts. Wait a minute.", 429)
    try:
        settings_, secrets = await _parsed(user, await _body(request), source_id)
    except LookupError:
        return _answer("Not found", 404)
    except EndpointError as exc:
        return _answer(str(exc))
    checks = await endpoints.run_checks(settings_, secrets)
    if not endpoints.checks_pass(checks):
        return JSONResponse({"error": "The test chat has to answer before you can save. Fix what failed and test again.",
                             "checks": checks}, status_code=400)
    try:
        if source_id is None:
            source_id = await asyncio.to_thread(endpoints.create, user, settings_, secrets, checks)
            status = "created"
        else:
            status = await asyncio.to_thread(endpoints.update, user, source_id, settings_, secrets, checks)
    except LookupError:
        return _answer("Not found", 404)
    except EndpointError as exc:
        return _answer(str(exc))
    return JSONResponse({"ok": True, "id": source_id, "status": status, "checks": checks})


@router.post("/sources/endpoints")
async def endpoint_create(request: Request):
    return await _save(request, None)


@router.post("/sources/endpoints/{source_id}")
async def endpoint_update(request: Request, source_id: int):
    return await _save(request, source_id)


@router.post("/sources/endpoints/{source_id}/share")
async def endpoint_share(request: Request, source_id: int):
    user, fail = await _caller(request)
    if fail:
        return fail
    body = await _body(request)
    return await _run(endpoints.set_share, user, source_id, str(body.get("share") or "")) or JSONResponse({"ok": True})


@router.post("/sources/endpoints/{source_id}/terms")
async def endpoint_terms(request: Request, source_id: int):
    user, fail = await _caller(request)
    if fail:
        return fail
    body = await _json_object(request)
    if not body or body.keys() - {"cap_person", "cap_total", "models"}:
        return _answer("Invalid endpoint limits.")
    if any(type(body[k]) not in (str, int) for k in ("cap_person", "cap_total") if k in body):
        return _answer("Invalid daily limit.")
    return await _run(endpoints.set_terms, user, source_id, body.get("cap_person"), body.get("cap_total"),
                      body.get("models")) or JSONResponse({"ok": True})


@router.post("/sources/endpoints/{source_id}/invite")
async def endpoint_invite(request: Request, source_id: int):
    user, fail = await _caller(request)
    if fail:
        return fail
    if not limiter.allow(f"endpoint-invite:{user['id']}", 20, 3600):
        return _answer("Too many invitations. Try again later.", 429)
    body = await _body(request)
    return await _run(endpoints.invite, user, source_id, str(body.get("email") or "")[:320]) or JSONResponse(
        {"ok": True, "message": "If that account exists, it can now find this endpoint on Sources."})


@router.post("/sources/endpoints/{source_id}/invite/{target_id}/remove")
async def endpoint_uninvite(request: Request, source_id: int, target_id: int):
    user, fail = await _caller(request)
    if fail:
        return fail
    return await _run(endpoints.uninvite, user, source_id, target_id) or JSONResponse({"ok": True})


@router.post("/sources/endpoints/{source_id}/delete")
async def endpoint_delete(request: Request, source_id: int):
    user, fail = await _caller(request)
    if fail:
        return fail
    return await _run(endpoints.remove, user, source_id) or JSONResponse({"ok": True})


@router.post("/sources/endpoints/{source_id}/use")
async def endpoint_use(request: Request, source_id: int):
    user, fail = await _caller(request)
    if fail:
        return fail
    body = await _body(request)
    on, ack = body.get("on") is True, body.get("ack") is True
    return await _run(endpoints.set_use, user, source_id, on, ack) or JSONResponse({"ok": True, "on": on})


@router.post("/sources/endpoints/{source_id}/hide")
async def endpoint_hide(request: Request, source_id: int):
    user, fail = await _caller(request)
    if fail:
        return fail
    body = await _body(request)
    hidden = body.get("hidden") is True
    return await _run(endpoints.set_hidden, user, source_id, hidden) or JSONResponse({"ok": True, "hidden": hidden})


@router.get("/sources/endpoints/{source_id}/models")
async def endpoint_models(request: Request, source_id: int):
    """The endpoint's models with this user's on/off state, fetched now."""
    user, fail = await _caller(request)
    if fail:
        return fail
    rows = await endpoints.model_rows(user, source_id)
    if rows is None:
        return _answer("Not found", 404)
    return JSONResponse({"models": rows}, headers={"Cache-Control": "no-store"})


@router.post("/admin/endpoints/{source_id}/approve")
async def endpoint_approve(request: Request, source_id: int):
    user, redir = await asyncio.to_thread(require_admin, request)
    if fail := _admin_gate(user, redir):
        return fail
    body = await _body(request)
    version = body.get("version")
    if not isinstance(version, str) or not version:
        return _answer("Reload before approving.", 409)
    return await _run(endpoints.approve, user["id"], source_id, str(body.get("mode") or "normal"), version) or JSONResponse({"ok": True})


@router.post("/admin/endpoints/{source_id}/reject")
async def endpoint_reject(request: Request, source_id: int):
    user, redir = await asyncio.to_thread(require_admin, request)
    if fail := _admin_gate(user, redir):
        return fail
    body = await _body(request)
    return await _run(endpoints.reject, user["id"], source_id, str(body.get("reason") or "")) or JSONResponse({"ok": True})


@router.post("/admin/endpoints/{source_id}/revoke")
async def endpoint_revoke(request: Request, source_id: int):
    user, redir = await asyncio.to_thread(require_admin, request)
    if fail := _admin_gate(user, redir):
        return fail
    return await _run(endpoints.revoke, user["id"], source_id) or JSONResponse({"ok": True})


@router.post("/admin/endpoints/{source_id}/check")
async def endpoint_recheck(request: Request, source_id: int):
    user, redir = await asyncio.to_thread(require_admin, request)
    if fail := _admin_gate(user, redir):
        return fail
    if not limiter.allow(f"endpoint-check:{user['id']}", 8, 60):
        return _answer("Too many checks. Wait a minute.", 429)
    try:
        checks = await endpoints.recheck(source_id)
    except LookupError:
        return _answer("Not found", 404)
    return JSONResponse({"ok": endpoints.checks_pass(checks), "checks": checks})
