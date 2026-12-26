"""Account avatar and redirects for installed apps and old bookmarks."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse

from .. import assistant_avatar, chat_tx, db
from .deps import _chat_auth, _json_object, require_user

router = APIRouter()
_NO_STORE = {"Cache-Control": "no-store"}


@router.get("/assistant")
@router.get("/start")
async def start(request: Request):
    _, redir = await asyncio.to_thread(require_user, request)
    return redir or RedirectResponse("/chat", status_code=303)


def _profile(uid: int, spec=None):
    with db.tx() as conn:
        if spec is not None:
            stored = assistant_avatar.encode(assistant_avatar.normalize(spec))
            now = db.now()
            conn.execute(
                """INSERT INTO assistant_profiles(user_id, name, avatar, settings, setup_done, created_at, updated_at)
                   VALUES(?,?,?,'{}',0,?,?) ON CONFLICT(user_id) DO UPDATE SET avatar=excluded.avatar, updated_at=excluded.updated_at""",
                (uid, assistant_avatar.random_name(uid), stored, now, now),
            )
        row = conn.execute("SELECT name, avatar FROM assistant_profiles WHERE user_id=?", (uid,)).fetchone()
        profile = ({"name": row["name"], "avatar": json.loads(row["avatar"])} if row else
                   {"name": assistant_avatar.random_name(uid), "avatar": assistant_avatar.default_for(uid)})
        data = {"profile": profile}
        if spec is not None:
            chat_tx.event(conn, uid, "assistant.updated", None, data)
        return data


@router.get("/assistant/entry")
async def avatar_entry(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    return JSONResponse(await asyncio.to_thread(_profile, user["id"]), headers=_NO_STORE)


@router.put("/assistant/avatar")
async def avatar_put(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    raw = await _json_object(request)
    try:
        data = await asyncio.to_thread(_profile, user["id"], raw)
    except assistant_avatar.AvatarError as exc:
        raise HTTPException(422, str(exc)) from None
    return JSONResponse(data, headers=_NO_STORE)
