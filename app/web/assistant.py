"""The assistant's page and API (docs/assistant.md › Core). The page itself is
wave 2's; these routes hand it and the brain the profile, the board and the
assistant's thread, whose turns go through the normal /chat/threads routes."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .. import assistant, assistant_actions, assistant_avatar, assistant_brain, assistant_decisions, db, speech
from ..security import ensure_csrf
from .deps import _chat_auth, _json_object, render, require_user
from .models import _models_page_families

router = APIRouter()

_NO_STORE = {"Cache-Control": "no-store"}


@router.get("/assistant", response_class=HTMLResponse)
async def assistant_page(request: Request):
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return redir
    data = await asyncio.to_thread(assistant.state, user["id"], workspace=True)
    available, _locked = await _models_page_families(user)
    # models: what the settings sheet offers, from the same source as /chat's picker.
    models = [{"type": group["type"], "title": group["title"],
               "models": [{"id": m["id"], "name": m.get("name") or m["id"]} for m in group["models"]]}
              for group in available]
    projects = await asyncio.to_thread(db.fetchall, "SELECT id, name FROM user_projects WHERE user_id=? ORDER BY name",
                                       (user["id"],))
    config = {**data, "models": models, "csrf": ensure_csrf(request), "speech": speech.available(),
              "projects": [dict(row) for row in projects]}
    return render(request, "assistant.html", user, assistant_config=config, assistant_label=assistant.ASSISTANT_LABEL)


@router.get("/start")
async def start(request: Request):
    """The installed app's start_url: the assistant or the chats, by the
    user's open_on setting."""
    user, redir = await asyncio.to_thread(require_user, request)
    if redir:
        return redir
    profile = await asyncio.to_thread(assistant.profile, user["id"])
    return RedirectResponse("/chat" if profile["settings"]["open_on"] == "chat" else "/assistant", status_code=303)


@router.get("/assistant/entry")
async def assistant_entry(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    return JSONResponse(await asyncio.to_thread(assistant.entry, user["id"]), headers=_NO_STORE)


@router.post("/assistant/search")
async def search_history(request: Request):
    from .. import assistant_search

    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    args = await _json_object(request)

    def search():
        settings = assistant.profile(user["id"])["settings"]
        return assistant_search.search(user["id"], settings, args)

    try:
        return JSONResponse(await asyncio.to_thread(search), headers=_NO_STORE)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None


@router.get("/assistant/history")
async def history(request: Request, before: str = "", limit: int = 40):
    from .. import assistant_history

    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    try:
        page = await asyncio.to_thread(assistant_history.page, user["id"], before=before, limit=limit)
    except assistant.AssistantError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    return JSONResponse(page, headers=_NO_STORE)


@router.delete("/assistant/history")
async def clear_history(request: Request):
    from .. import assistant_history

    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    try:
        await asyncio.to_thread(assistant_history.clear, user["id"])
    except assistant.AssistantError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    return JSONResponse({"ok": True}, headers=_NO_STORE)


@router.get("/assistant/media/{path:path}")
async def media(request: Request, path: str):
    from .. import assistant_media

    return await assistant_media.serve(request, path)


@router.get("/assistant/receipts")
async def receipts(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    rows = await asyncio.to_thread(assistant_actions.receipts, user["id"])
    rows.update(await asyncio.to_thread(assistant_decisions.own_receipts, user["id"]))
    data = {"receipts": rows}
    work = await asyncio.to_thread(assistant_actions.delegations, user["id"])
    if work:
        data["delegations"] = work
    return JSONResponse(data, headers=_NO_STORE)


@router.post("/assistant/delegations/{ident}/release")
async def release_held(request: Request, ident: str):
    from .. import chat_runs

    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    try:
        thread = await asyncio.to_thread(assistant_actions.release_held, user["id"], ident)
    except assistant_actions.ActionError as exc:
        raise HTTPException(409, str(exc)) from None
    chat_runs.schedule_wake(user["id"], thread)
    return JSONResponse({"ok": True}, headers=_NO_STORE)


@router.post("/assistant/receipts")
async def dismiss_proposal(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    try:
        result = await asyncio.to_thread(assistant_actions.dismiss, user["id"], raw.get("proposal"))
    except assistant_actions.ActionError as exc:
        raise HTTPException(422, str(exc)) from None
    return JSONResponse(result, headers=_NO_STORE)


@router.get("/assistant/state")
async def assistant_state(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    data = await asyncio.to_thread(assistant.state, user["id"], workspace=request.query_params.get("workspace") == "1")
    return JSONResponse(data, headers=_NO_STORE)


@router.patch("/assistant/profile")
async def assistant_profile(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    try:
        profile = await asyncio.to_thread(assistant.update_profile, user["id"], raw)
    except assistant.AssistantError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    model = await asyncio.to_thread(assistant_brain.default_model, user["id"])
    return JSONResponse({"profile": profile, "model": model}, headers=_NO_STORE)


@router.get("/assistant/brief")
async def assistant_brief(request: Request):
    """{text, fingerprint, generated_at, pending}; never waits on the model."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    return JSONResponse(await assistant_brain.brief(user["id"]), headers=_NO_STORE)


@router.post("/assistant/seen")
async def assistant_seen(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    return JSONResponse({"ok": True, "last_seen": await asyncio.to_thread(assistant.mark_seen, user["id"])},
                        headers=_NO_STORE)


@router.post("/assistant/questions/{public_id}/dismiss")
async def assistant_question_dismiss(request: Request, public_id: str):
    """Drop a chat's open question from the board without answering it."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not await asyncio.to_thread(assistant_decisions.dismiss_question, user["id"], public_id):
        raise HTTPException(404, "No open question in that chat")
    return JSONResponse({"ok": True}, headers=_NO_STORE)


@router.post("/assistant/acks")
async def assistant_ack(request: Request):
    """{ack, later?, undo?}: hide one board item for a while or (failures)
    for good, or show it again. The board updates."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    try:
        await asyncio.to_thread(assistant.acknowledge, user["id"], raw.get("ack"),
                                later=raw.get("later") is True, undo=raw.get("undo") is True)
    except assistant.AssistantError as exc:
        raise HTTPException(exc.status_code, exc.detail) from None
    return JSONResponse({"ok": True}, headers=_NO_STORE)


@router.post("/assistant/actions")
async def assistant_action(request: Request):
    """Confirm a proposal card: {ok: true, result_text} or {ok: false, error}."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    status, body = await assistant_actions.confirm(user["id"], raw)
    return JSONResponse(body, status_code=status, headers=_NO_STORE)


@router.put("/assistant/avatar")
async def assistant_avatar_put(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    try:
        profile = await asyncio.to_thread(assistant.set_avatar, user["id"], raw)
    except assistant_avatar.AvatarError as exc:
        raise HTTPException(422, str(exc)) from None
    return JSONResponse({"profile": profile}, headers=_NO_STORE)
