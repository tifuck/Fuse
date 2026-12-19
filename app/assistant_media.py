"""Read images already in a chat. Never follow a URL, read a path or use a
user-wide image lookup: the same user may have a project outside reach."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from itertools import islice

from fastapi import HTTPException, Request, Response

from . import assistant, assistant_actions, assistant_brain, chat_images, chat_views, db, file_images

MAX_IMAGES = 5
_TAIL_CHARS = 16 * 1024 * 1024
_MAX_CHARS = 4 * ((file_images.MAX_OUTPUT + 2) // 3) + 40
_PREVIEW = re.compile(r"/chat/runs/([A-Za-z0-9_-]{1,80})/images/([A-Za-z0-9_-]{1,80})")
_ID = re.compile(r"[0-9a-f]{64}")


def _tail(conn, column, source, args):
    # Native SQL keeps arrays intact. Bound the number of messages and
    # the characters in one fetch, including legacy rows with inline images.
    row = conn.native(f"SELECT JSON_LENGTH({column}) AS n FROM {source}", args).fetchone()
    n = int(row["n"] or 0) if row else 0
    if not n:
        return []
    for count in (100, 10, 2):
        path = f"$[{max(0, n - count)} to {n - 1}]"
        row = conn.native(f"SELECT LEFT(JSON_EXTRACT({column}, %s), {_TAIL_CHARS}) AS tail FROM {source}",
                          (path, *args)).fetchone()
        if not row or not row["tail"]:
            return []
        if len(row["tail"]) >= _TAIL_CHARS:
            continue
        try:
            messages = json.loads(row["tail"])
        except ValueError:
            return []
        return [m for m in messages if isinstance(m, dict)] if isinstance(messages, list) else []
    return []


def _screenshots(conn, uid, tid, run_id, *, live=False):
    rows = _tail(conn, "provider_messages", "chat_runs WHERE id=%s AND user_id=%s AND thread_id=%s",
                 (run_id, uid, tid))
    for msg in reversed(rows):
        parts = msg.get("content")
        if msg.get("role") != "user":
            continue
        # The live provider history replays earlier turns too. Only the
        # current turn's screenshots precede the latest user attachments.
        if live and chat_views._image_events(msg) is None:
            break
        if not isinstance(parts, list):
            continue
        for i in range(len(parts) - 1, 0, -1):
            url = chat_images._url(parts[i])
            label = parts[i - 1]
            if not url or not isinstance(label, dict) or label.get("type") != "text":
                continue
            text = label.get("text")
            if not isinstance(text, str) or not text.startswith(chat_views._IMAGE_ENVELOPE):
                continue
            try:
                meta = json.loads(text.partition("\n")[2])
            except ValueError:
                continue
            if isinstance(meta, dict) and isinstance(meta.get("event_id"), str):
                yield meta["event_id"], url, meta.get("path")


def _sources(conn, uid, tid):
    # A live turn saves its screenshots before its traces reach the thread.
    active = conn.execute("SELECT id FROM chat_runs WHERE active_parent_thread=? AND user_id=?", (tid, uid)).fetchone()
    if active:
        for _, url, path in _screenshots(conn, uid, tid, active["id"], live=True):
            yield url, path
    messages = _tail(conn, "messages", "chat_threads WHERE id=%s AND user_id=%s", (tid, uid))
    runs = {}
    for msg in reversed(messages):
        if msg.get("role") == "user":
            for att in reversed(msg.get("attachments") or []):
                if isinstance(att, dict) and att.get("kind") == "image":
                    yield att.get("data"), att.get("name")
        elif msg.get("role") == "assistant":
            for tool in reversed(msg.get("tools") or []):
                if not isinstance(tool, dict) or tool.get("name") != "read_file":
                    continue
                image = tool.get("image")
                match = _PREVIEW.fullmatch(str(image.get("preview_url"))) if isinstance(image, dict) else None
                if not match:
                    continue
                run_id, event = match.groups()
                if run_id not in runs:
                    if len(runs) >= MAX_IMAGES:
                        continue
                    runs[run_id] = {key: (url, path) for key, url, path in _screenshots(conn, uid, tid, run_id)}
                if event in runs[run_id]:
                    yield runs[run_id][event]


def _images(uid, settings, chat, limit, wanted=None):
    target = assistant_actions._target(uid, chat)
    if not assistant_brain.reaches(assistant_brain.level_for(settings, target["project_id"]), "read"):
        raise assistant_actions.ActionError("reading chat images needs read reach for that chat")
    public, tid = target["public_id"], target["id"]
    found, seen = [], set()
    with db.tx() as conn:
        for url, path in islice(_sources(conn, uid, tid), 64):
            if not isinstance(url, str) or len(url) > _MAX_CHARS or not url.isascii():
                continue
            ref = chat_images.is_ref(url)
            sha = url[len(chat_images.PREFIX):] if ref else hashlib.sha256(url.encode()).hexdigest()
            ident = hashlib.sha256(f"{public}:{sha}".encode()).hexdigest()
            if ident in seen or (wanted is not None and ident != wanted):
                continue
            if ref:
                row = conn.execute("SELECT url FROM chat_images WHERE thread_id=? AND user_id=? AND sha=? "
                                   "AND LENGTH(url)<=?", (tid, uid, sha, _MAX_CHARS)).fetchone()
                if not row or hashlib.sha256(row["url"].encode()).hexdigest() != sha:
                    continue
                url = row["url"]
            mime = chat_images._attachment_mime(url)
            if mime not in ("image/png", "image/jpeg", "image/webp"):
                continue
            data = url.partition(",")[2]
            try:
                pixels = base64.b64decode(data, validate=True)
            except ValueError:
                continue
            if not 0 < len(pixels) <= file_images.MAX_OUTPUT:
                continue
            title = path.replace("\\", "/").rsplit("/", 1)[-1].strip() if isinstance(path, str) else ""
            found.append({"id": ident, "chat": public, "title": title[:200] or "Chat image",
                          "url": f"/assistant/media/{public}/{ident}", "image": {"mime": mime, "data": data}})
            seen.add(ident)
            if len(found) >= limit:
                break
    return found


def recent(uid, settings, chat, limit=MAX_IMAGES) -> list[dict]:
    """Newest first, with the base64 payload for a read_file image part."""
    if type(limit) is not int or limit < 1:
        raise assistant_actions.ActionError("limit must be a positive integer")
    return _images(uid, settings, chat, min(limit, MAX_IMAGES))


def present(uid, settings, chat, ids) -> list[dict]:
    """Revalidate the whole selection and keep the requested order, without pixels."""
    if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_IMAGES
            or not all(isinstance(i, str) and _ID.fullmatch(i) for i in ids) or len(set(ids)) != len(ids)):
        raise assistant_actions.ActionError("select 1 to 5 distinct image ids from this chat")
    images = {item["id"]: item for item in recent(uid, settings, chat)}
    if not all(i in images for i in ids):
        raise assistant_actions.ActionError("image no longer available among this chat's recent images")
    return [{key: images[i][key] for key in ("url", "title", "chat")} for i in ids]


def _lookup(uid, path):
    chat, _, ident = path.partition("/")
    if not _ID.fullmatch(ident) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", chat):
        return None
    try:
        row = db.fetchone("SELECT settings FROM assistant_profiles WHERE user_id=?", (uid,))
        settings = assistant._settings(row["settings"]) if row else assistant.default_settings()
        items = _images(uid, settings, chat, 1, ident)
    except assistant_actions.ActionError:
        return None
    if items:
        image = items[0]["image"]
        return image["mime"], base64.b64decode(image["data"])


async def serve(request: Request, path: str):
    from .web.deps import _chat_auth

    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    image = await asyncio.to_thread(_lookup, user["id"], path)
    if not image:
        raise HTTPException(404, "Image unavailable")
    mime, pixels = image
    return Response(pixels, media_type=mime, headers={
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cross-Origin-Resource-Policy": "same-origin",
    })
