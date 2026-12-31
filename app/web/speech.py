from __future__ import annotations

import asyncio
import logging

import httpx
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from .. import jev, speech, tts
from ..config import settings
from ..security import allowed_base_url, limiter
from . import call
from .deps import _chat_auth, _notices, render, require_admin

router = APIRouter()
logger = logging.getLogger(__name__)


def _fail(message: str, status: int) -> JSONResponse:
    return JSONResponse(
        {"error": {"message": message, "type": "speech", "code": status}},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/speech/transcribe")
async def speech_transcribe(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not speech.available():
        return _fail("Speech to text is off.", 404)
    # Live dictation re-sends the open phrase about once a second.
    if not limiter.allow(f"speech:{user['id']}", 240, 60):
        return _fail("Too many dictation requests. Wait a moment.", 429)
    body = await request.body()
    try:
        speech.check_wav(body)
    except ValueError as exc:
        return _fail(str(exc), 400)
    try:
        text = await speech.transcribe(body)
    except speech.SpeechError as exc:
        logger.warning("Speech transcription failed: %s", exc)
        return _fail("The speech server could not transcribe that.", 502)
    except httpx.HTTPError as exc:
        logger.warning("Speech transcription failed: %s", str(exc) or type(exc).__name__)
        return _fail("The speech server did not answer.", 502)
    return JSONResponse({"text": text}, headers={"Cache-Control": "no-store"})


@router.post("/admin/speech")
def admin_speech_save(
    request: Request,
    base_url: str = Form(""),
    api_key: str = Form(""),
    model: str = Form(""),
    enabled: str = Form("0"),
    insecure: str = Form("0"),
):
    user, redir = require_admin(request)
    if redir:
        return redir
    if not (settings.speech_enabled or settings.call_enabled):
        raise HTTPException(404, "Speech to text is off (SPEECH_ENABLED, CALL_ENABLED).")
    from .source_routes.admin_pages import _admin_sources_ctx

    url, name, key = base_url.strip(), model.strip()[:200], api_key.strip()
    on = enabled in ("1", "on", "true")
    error = _form_error(url, name, key, on, "speech to text")
    if error:
        return render(request, "admin_sources.html", user, **_admin_sources_ctx(error=error), status_code=400)
    speech.save(base_url=url, model=name, api_key=key, verify=insecure not in ("1", "on", "true"), enabled=on)
    _notices[user["id"]] = "Speech to text saved."
    return RedirectResponse("/admin/sources#speech", status_code=303)


def _form_error(url: str, name: str, key: str, on: bool, what: str) -> str | None:
    if url and not allowed_base_url(url, allow_private=True):
        return "Base URL must be http(s) and not a metadata host."
    if len(key) > 4096 or any(ord(c) < 32 or 0xD800 <= ord(c) <= 0xDFFF for c in key):
        return "API key must be at most 4096 valid characters."
    if on and not (url and name):
        return f"Set a base URL and a model before turning {what} on."
    return None


@router.post("/speech/speak")
async def speech_speak(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not await asyncio.to_thread(tts.available):
        return _fail("Text to speech is off.", 404)
    if not limiter.allow(f"tts:{user['id']}", 30, 60):
        return _fail("Too many read-aloud requests. Wait a moment.", 429)
    try:
        payload = await request.json()
    except ValueError:
        return _fail("Send JSON with the text to read.", 400)
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str) or not text.strip() or len(text) > 200_000:
        return _fail("Send the text to read.", 400)
    try:
        audio, kind = await tts.synthesize(text, user_id=user["id"])
    except tts.SpeechError as exc:
        logger.warning("Text to speech failed: %s", exc)
        return _fail("The speech server could not read that.", 502)
    except httpx.HTTPError as exc:
        logger.warning("Text to speech failed: %s", str(exc) or type(exc).__name__)
        return _fail("The speech server did not answer.", 502)
    return Response(audio, media_type=kind, headers={"Cache-Control": "no-store"})


@router.get("/speech/voices")
async def speech_voices(request: Request):
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    cfg = await asyncio.to_thread(tts.backend)
    if cfg is None:
        return _fail("Text to speech is off.", 404)
    return {"voices": await tts.voices(cfg), "voice": await tts.voice_for(user["id"], cfg)}


@router.put("/speech/voice")
async def speech_voice(request: Request):
    """The voice this user hears. A call in progress says something in it."""
    user, err = await asyncio.to_thread(_chat_auth, request)
    if err:
        return err
    if not limiter.allow(f"voice:{user['id']}", 30, 60):
        return _fail("Too many voices at once. Wait a moment.", 429)
    try:
        payload = await request.json()
    except ValueError:
        payload = None
    voice = payload.get("voice") if isinstance(payload, dict) else None
    found = await tts.pick(user["id"], voice) if isinstance(voice, str) and len(voice) <= tts.VOICE_MAX else None
    if found is None:
        return _fail("The speech server has no such voice.", 400)
    await call.sample(user["id"], found["name"])
    return {"voice": found["id"]}


@router.post("/admin/tts")
def admin_tts_save(
    request: Request,
    base_url: str = Form(""),
    api_key: str = Form(""),
    model: str = Form(""),
    voice: str = Form(""),
    enabled: str = Form("0"),
    insecure: str = Form("0"),
):
    user, redir = require_admin(request)
    if redir:
        return redir
    from .source_routes.admin_pages import _admin_sources_ctx

    url, name, key, said = base_url.strip(), model.strip()[:200], api_key.strip(), voice.strip()[:80]
    on = enabled in ("1", "on", "true")
    error = _form_error(url, name, key, on, "text to speech")
    if error:
        return render(request, "admin_sources.html", user, **_admin_sources_ctx(error=error), status_code=400)
    tts.save(base_url=url, model=name, voice=said, api_key=key, verify=insecure not in ("1", "on", "true"), enabled=on)
    _notices[user["id"]] = "Text to speech saved. Run Test to turn Read aloud on."
    return RedirectResponse("/admin/sources#tts", status_code=303)


@router.post("/admin/judge")
def admin_judge_save(
    request: Request,
    base_url: str = Form(""),
    api_key: str = Form(""),
    model: str = Form(""),
    enabled: str = Form("0"),
    insecure: str = Form("0"),
):
    user, redir = require_admin(request)
    if redir:
        return redir
    from .source_routes.admin_pages import _admin_sources_ctx

    url, name, key = base_url.strip(), model.strip()[:200], api_key.strip()
    on = enabled in ("1", "on", "true")
    error = _form_error(url, name, key, on, "the permission judge")
    if error:
        return render(request, "admin_sources.html", user, **_admin_sources_ctx(error=error), status_code=400)
    jev.save(base_url=url, model=name, api_key=key, verify=insecure not in ("1", "on", "true"), enabled=on)
    _notices[user["id"]] = "Permission judge saved. Run Test to put Auto mode on it."
    return RedirectResponse("/admin/sources#judge", status_code=303)
