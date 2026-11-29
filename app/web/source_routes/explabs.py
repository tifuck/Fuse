"""Experiential Labs per-user routes: provider pins on the caller's own key.
The key routes stay in app/web/sources.py."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from ...security import limiter
from ...sources import explabs as explabs_mod
from ..deps import require_user

router = APIRouter()


async def _owner_json(request: Request):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return None, None, JSONResponse({"error": "auth"}, status_code=401)
    if not await asyncio.to_thread(explabs_mod.user_has_explabs, user["id"]):
        return None, None, JSONResponse({"error": "Add your Experiential Labs key first."}, status_code=400)
    if request.method == "GET":
        return user, {}, None
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        return None, None, JSONResponse({"error": "Invalid JSON"}, status_code=400)
    return user, body, None


async def _by_id(user_id: int) -> dict:
    catalog = await asyncio.to_thread(explabs_mod.cached_catalog, user_id)
    if catalog is None:
        try:
            catalog = await explabs_mod.fetch_catalog(user_id)
        except explabs_mod.CatalogError:
            catalog = {}
    return catalog.get("by_id") or {}


@router.get("/sources/explabs/providers")
async def explabs_model_providers(request: Request, model: str = ""):
    user, _body, err = await _owner_json(request)
    if err:
        return err
    model = explabs_mod.upstream_id(model.strip())
    if model not in await _by_id(user["id"]):
        return JSONResponse({"error": "Unknown model."}, status_code=404)
    if not limiter.allow(f"explabs-providers:{user['id']}", 60, 60):
        return JSONResponse({"error": "Too many requests. Try again in a minute."}, status_code=429)
    rows = await explabs_mod.fetch_model_providers(user["id"], model)
    if rows is None:
        return JSONResponse({"error": "Experiential Labs is not reachable right now."}, status_code=503)
    selected = (await asyncio.to_thread(explabs_mod.provider_pins, user["id"])).get(model) or []
    return JSONResponse({"providers": rows, "selected": selected})


@router.post("/sources/explabs/providers")
async def explabs_model_providers_save(request: Request):
    user, body, err = await _owner_json(request)
    if err:
        return err
    model = explabs_mod.upstream_id(str(body.get("model") or "").strip())
    names = body.get("providers")
    if model not in await _by_id(user["id"]) or not isinstance(names, list):
        return JSONResponse({"error": "Invalid request."}, status_code=400)
    saved = await asyncio.to_thread(
        explabs_mod.set_model_providers, user["id"], model, [n for n in names if isinstance(n, str)]
    )
    if not saved:
        return JSONResponse(
            {"error": f"You can pin providers on up to {explabs_mod.MAX_PINNED_MODELS} models."}, status_code=400
        )
    selected = (await asyncio.to_thread(explabs_mod.provider_pins, user["id"])).get(model) or []
    return JSONResponse({"selected": selected})
