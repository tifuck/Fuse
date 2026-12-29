from __future__ import annotations

import asyncio
import tempfile

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from .. import chat_backup, chats, context_meter, db, hosts, memory, permissions, retention, secret_guard
from ..config import settings as app_settings
from ..search import egress
from ..security import limiter
from .deps import _chat_auth, _json_object, render, require_user

router = APIRouter()


@router.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request):
    """Personal settings that used to be scattered: chat defaults lived only
    in the chat Context sheet, coding-agent switches under Machines ›
    Advanced, and password change had an endpoint but no page."""
    user, redir = require_user(request)
    if redir:
        return redir
    return render(
        request,
        "settings.html",
        user,
        context=chats.get_user_context(user["id"]),
        compaction=context_meter.public_config(),
        agent=hosts.settings_for(user["id"]),
        cleanup=retention.get_settings(user["id"]),
        memories=memory.list_all(user["id"]),
        memory_types=memory.TYPES,
        memory_available=bool(app_settings.memory_enabled),
        memory_projects=[
            {"id": int(r["id"]), "label": f"{r['name']} ({r['host_alias']})" if r["host_alias"] else r["name"]}
            for r in db.fetchall(
                "SELECT p.id, p.name, h.alias AS host_alias FROM user_projects p "
                "JOIN user_hosts h ON h.id=p.host_id AND h.user_id=p.user_id "
                "WHERE p.user_id=? ORDER BY h.sort_order, h.alias, p.name",
                (user["id"],),
            )
        ],
        secrets=secret_guard.overview(user["id"]),
        web=egress.overview(user["id"]),
    )


@router.get("/settings/web")
def web_get(request: Request):
    user, err = _chat_auth(request)
    if err:
        return err
    return JSONResponse(egress.overview(user["id"]), headers={"Cache-Control": "no-store"})


@router.post("/settings/web")
async def web_set(request: Request):
    """The connectors this user's web searches and page reads leave through."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    ids = raw.get("machines")
    if not {"machines"} <= set(raw) <= {"machines", "proxies"} or not isinstance(ids, list) or len(ids) > 500 \
            or any(type(i) is not int for i in ids):
        raise HTTPException(422, "machines must be a list of machine ids")
    proxies = raw.get("proxies", {})
    if not isinstance(proxies, dict) or len(proxies) > 500 or any(
        not (k.isascii() and k.isdigit()) or len(k) > 18 or not isinstance(v, str) or len(v) > egress.PROXY_MAX for k, v in proxies.items()
    ):
        raise HTTPException(422, "proxies must map machine ids to proxy URLs")
    try:
        saved = await asyncio.to_thread(_save_web, user["id"], ids, {int(k): v for k, v in proxies.items()})
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    return JSONResponse(saved, headers={"Cache-Control": "no-store"})


def _save_web(user_id: int, ids: list[int], proxies: dict[int, str]) -> dict:
    egress.save(user_id, ids, proxies)
    return egress.overview(user_id)


@router.post("/settings/web/detect")
async def web_detect(request: Request):
    """Read each online connector's public IP through the connector itself."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"web-detect:{user['id']}", 6, 60):
        raise HTTPException(429, "Too many checks. Try again in a minute.")
    await egress.detect(user["id"])
    return JSONResponse(await asyncio.to_thread(egress.overview, user["id"]), headers={"Cache-Control": "no-store"})


def _secrets_json(user_id: int) -> JSONResponse:
    return JSONResponse(secret_guard.overview(user_id), headers={"Cache-Control": "no-store"})


@router.get("/settings/secrets")
def secrets_get(request: Request):
    user, err = _chat_auth(request)
    if err:
        return err
    return _secrets_json(user["id"])


@router.post("/settings/secrets")
async def secrets_set(request: Request):
    """Switches, a typed value to protect (with env: as an environment
    secret under that name), or a change to one kept value."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    if set(raw) - {"protect", "offer", "label", "value", "env", "id", "protected"}:
        raise HTTPException(422, "Unsupported fields")
    for key in ("protect", "offer", "protected", "env"):
        if key in raw and not isinstance(raw[key], bool):
            raise HTTPException(422, f"{key} must be true or false")
    if "value" in raw:
        if not isinstance(raw["value"], str) or not isinstance(raw.get("label", ""), str):
            raise HTTPException(422, "Invalid value")
        try:
            await asyncio.to_thread(secret_guard.add_manual, user["id"], raw.get("label", ""), raw["value"],
                                    env=raw.get("env", False))
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from None
    elif "id" in raw:
        if not isinstance(raw["id"], int) or isinstance(raw["id"], bool) or "protected" not in raw:
            raise HTTPException(422, "Invalid change")
        if not await asyncio.to_thread(secret_guard.set_status, user["id"], raw["id"], raw["protected"]):
            raise HTTPException(404, "Not found")
    else:
        await asyncio.to_thread(secret_guard.set_switches, user["id"], protect=raw.get("protect"), offer_on=raw.get("offer"))
    return await asyncio.to_thread(_secrets_json, user["id"])


@router.post("/settings/secrets/{secret_id}/reveal")
def secrets_reveal(request: Request, secret_id: int):
    """A kept value, shown to its owner when they ask for it. A POST, so it
    needs the session's CSRF token and is never cached, linked or prefetched;
    the page and the list never carry values."""
    user, err = _chat_auth(request)
    if err:
        return err
    if not limiter.allow(f"secret-reveal:{user['id']}", 30, 60):
        raise HTTPException(429, "Too many requests")
    shown = secret_guard.reveal(user["id"], secret_id)
    if shown is None:
        raise HTTPException(404, "Not found")
    return JSONResponse(shown, headers={"Cache-Control": "no-store"})


@router.delete("/settings/secrets")
def secrets_reset(request: Request):
    user, err = _chat_auth(request)
    if err:
        return err
    secret_guard.delete(user["id"])
    permissions.prune_env_grants(user["id"], ())
    return _secrets_json(user["id"])


@router.delete("/settings/secrets/{secret_id}")
def secrets_delete(request: Request, secret_id: int):
    user, err = _chat_auth(request)
    if err:
        return err
    if not secret_guard.delete(user["id"], secret_id):
        raise HTTPException(404, "Not found")
    permissions.prune_env_grants(user["id"], secret_guard.env_names(user["id"]))
    return _secrets_json(user["id"])


@router.get("/settings/chat-backup")
def download_chats(request: Request):
    user, err = _chat_auth(request)
    if err:
        return err
    if not limiter.allow(f"chat-export:{user['id']}", 3, 60):
        raise HTTPException(429, "Too many downloads. Try again in a minute.")
    file = tempfile.TemporaryFile()
    try:
        size = chat_backup.export_chats(user["id"], file)
    except chats.ChatValidationError as exc:
        file.close()
        raise HTTPException(exc.status_code, exc.detail) from None
    except Exception:
        file.close()
        raise
    return StreamingResponse(iter(lambda: file.read(256 * 1024), b""), media_type="application/zip",
                             background=BackgroundTask(file.close), headers={
        "Cache-Control": "no-store", "Content-Encoding": "identity", "Content-Length": str(size),
        "Content-Disposition": f'attachment; filename="fuse-chats-{db.now()[:10]}.zip"',
    })


@router.post("/settings/chat-backup")
async def restore_chats(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if request.headers.get("content-type") != "application/zip":
        raise HTTPException(415, "Choose a Fuse chat backup ZIP.")
    if not limiter.allow(f"chat-import:{user['id']}", 5, 60):
        raise HTTPException(429, "Too many imports. Try again in a minute.")
    with tempfile.TemporaryFile() as file:
        size = 0
        try:
            async with asyncio.timeout(900):
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > chat_backup.MAX_BYTES:
                        raise HTTPException(413, "Chat backup exceeds 1 GiB.")
                    await run_in_threadpool(file.write, chunk)
        except TimeoutError:
            raise HTTPException(408, "Upload timed out.") from None
        try:
            counts = await run_in_threadpool(chat_backup.import_chats, user["id"], file)
        except chats.ChatValidationError as exc:
            raise HTTPException(exc.status_code, exc.detail) from None
    return JSONResponse(counts)


@router.get("/settings/cleanup")
def cleanup_get(request: Request):
    user, err = _chat_auth(request)
    if err:
        return err
    return JSONResponse(retention.get_settings(user["id"]), headers={"Cache-Control": "no-store"})


@router.post("/settings/memories", status_code=201)
async def memory_create(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    if set(raw) - {"name", "type", "description", "body", "project_id"}:
        raise HTTPException(422, "Unsupported memory fields")
    pid_raw = raw.get("project_id")
    pid = None
    if pid_raw not in (None, "", 0, "0"):
        try:
            pid = int(pid_raw)
        except (TypeError, ValueError):
            raise HTTPException(422, "Invalid project_id") from None
        proj = await asyncio.to_thread(hosts.resolve_project_id, user["id"], pid)
        if not proj:
            raise HTTPException(404, "Project not found")
    try:
        saved = await asyncio.to_thread(
            memory.save,
            user["id"],
            name=raw.get("name"),
            type=raw.get("type"),
            description=raw.get("description"),
            body=raw.get("body"),
            project_id=pid,
            scope="project" if pid is not None else "global",
            allow_replace=False,
        )
    except memory.MemoryConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except memory.MemoryRefused as exc:
        raise HTTPException(422, str(exc)) from None
    return JSONResponse({"ok": True, **saved}, status_code=201)


@router.put("/settings/memories/{memory_id}")
async def memory_edit(request: Request, memory_id: int):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    if set(raw) - {"type", "description", "body", "expected_updated_at"}:
        raise HTTPException(422, "Unsupported memory fields")
    expected = raw.get("expected_updated_at")
    if expected is not None and not isinstance(expected, str):
        raise HTTPException(422, "Invalid expected_updated_at")
    try:
        found = await asyncio.to_thread(
            memory.edit, user["id"], memory_id, type=raw.get("type"),
            description=raw.get("description"), body=raw.get("body"),
            expected_updated_at=expected,
        )
    except memory.MemoryConflict as exc:
        raise HTTPException(409, str(exc)) from None
    except memory.MemoryRefused as exc:
        raise HTTPException(422, str(exc)) from None
    if not found:
        raise HTTPException(404, "Memory not found")
    row = await asyncio.to_thread(
        db.fetchone, "SELECT updated_at FROM memories WHERE id=? AND user_id=?", (memory_id, user["id"])
    )
    return JSONResponse({"ok": True, "updated_at": row["updated_at"] if row else ""})


@router.delete("/settings/memories/{memory_id}")
def memory_delete(request: Request, memory_id: int):
    user, err = _chat_auth(request)
    if err:
        return err
    expected = request.query_params.get("expected_updated_at")
    try:
        deleted = memory.delete(user["id"], memory_id, expected_updated_at=expected)
    except memory.MemoryConflict as exc:
        raise HTTPException(409, str(exc)) from None
    if not deleted:
        raise HTTPException(404, "Memory not found")
    return JSONResponse({"ok": True})


@router.post("/settings/cleanup")
async def cleanup_set(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    try:
        data = await asyncio.to_thread(retention.set_settings, user["id"], raw)
    except retention.RetentionError as exc:
        raise HTTPException(422, str(exc)) from None
    return JSONResponse(data)
