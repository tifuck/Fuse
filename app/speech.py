"""Site-wide speech to text: one OpenAI-compatible /v1/audio/transcriptions
server (Speaches, whisper.cpp's server, OpenAI, ...) shared by every user.

Dictation needs SPEECH_ENABLED, call mode (app/call_session.py) CALL_ENABLED;
nothing here runs with both off. The admin then points it at
the server on /admin/sources#speech; that row is a `sources` row of type
"speech", which the model router ignores, and its key is an encrypted
`credentials` row like llama's. Audio is forwarded and never stored."""

from __future__ import annotations

import asyncio
import io
import json
import time
import wave

import httpx

from . import site_services
from .config import settings
from .sources import http_pool
from .sources.openai_compat import _v1

TYPE = "speech"
NAME = "Speech to text"
# One request's audio. The browser cuts longer dictation at pauses.
MAX_SECONDS = 30
ASR_TASK = "automatic-speech-recognition"
# A whole reply: a transcript or the server's model list.
REPLY_SECONDS = 60
REPLY_BYTES = 4_000_000


class SpeechError(Exception):
    pass


def ensure_source() -> int:
    return site_services.ensure(TYPE, NAME)


def backend() -> dict | None:
    """The live backend, or None while it is off or not set up."""
    return site_services.live(TYPE, tested=False)


def _config() -> dict | None:
    """The backend for dictation, which has a site switch of its own."""
    return backend() if settings.speech_enabled else None


def available() -> bool:
    return _config() is not None


def admin_view() -> dict:
    return site_services.admin_view(TYPE, NAME)


def save(*, base_url: str, model: str, api_key: str, verify: bool, enabled: bool) -> None:
    site_services.save(TYPE, NAME, base_url=base_url, model=model, api_key=api_key, verify=verify, enabled=enabled)


def check_wav(body: bytes) -> None:
    """Reject anything but a short mono 16-bit PCM WAV before it is forwarded."""
    try:
        with wave.open(io.BytesIO(body)) as w:
            ok = w.getnchannels() == 1 and w.getsampwidth() == 2 and 8000 <= w.getframerate() <= 48000
            seconds = w.getnframes() / w.getframerate()
    except (wave.Error, EOFError, ZeroDivisionError):
        raise ValueError("Audio must be a mono 16-bit WAV.") from None
    if not ok:
        raise ValueError("Audio must be a mono 16-bit WAV.")
    if seconds > MAX_SECONDS:
        raise ValueError(f"Audio is longer than {MAX_SECONDS} s.")


def silence_wav(seconds: float = 1.0, rate: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\0\0" * int(rate * seconds))
    return buf.getvalue()


def _client(cfg: dict, timeout: float) -> httpx.AsyncClient:
    """The shared client for these settings. Never close it."""
    return http_pool.client(timeout, verify=bool(cfg.get("verify", 1)))


def _headers(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"} if key else {}


async def _post(cfg: dict, key: str, audio: bytes) -> str:
    r, body = await site_services.fetch(
        _client(cfg, 30), "POST", _v1(cfg["base_url"]) + "/audio/transcriptions",
        seconds=REPLY_SECONDS, limit=REPLY_BYTES,
        headers=_headers(key),
        data={"model": cfg["model"], "response_format": "json"},
        files={"file": ("audio.wav", audio, "audio/wav")},
    )
    if r.status_code != 200:
        raise SpeechError(f"speech server returned HTTP {r.status_code}")
    try:
        return str(json.loads(body).get("text") or "").strip()
    except (ValueError, AttributeError):
        raise SpeechError("speech server returned no JSON text") from None


async def transcribe(audio: bytes, cfg: dict | None = None) -> str:
    """cfg: a backend() a call already holds; dictation's by default."""
    if cfg is None:
        cfg = await asyncio.to_thread(_config)
    if cfg is None:
        raise SpeechError("speech to text is off")
    return await _post(cfg, cfg["key"], audio)


_check = site_services.check


async def probe() -> dict:
    """The admin Test button: reach the server, find the model, time a request."""
    started = time.monotonic()
    row = await asyncio.to_thread(site_services.snapshot, TYPE)
    cfg = site_services.cfg(row)
    if not row or not cfg.get("base_url"):
        return {"ok": False, "error": "Save a base URL first.", "checks": []}
    key = site_services.snapshot_key(row)
    checks = []
    try:
        r, body = await site_services.fetch(_client(cfg, 10), "GET", _v1(cfg["base_url"]) + "/models",
                                            seconds=REPLY_SECONDS, limit=REPLY_BYTES, headers=_headers(key))
        data = json.loads(body).get("data") if r.status_code == 200 else None
        ids = [
            m["id"] for m in data or []
            if isinstance(m, dict) and m.get("id") and m.get("task", ASR_TASK) == ASR_TASK
        ]
        checks.append(_check("Server", r.status_code == 200, ", ".join(ids) or f"HTTP {r.status_code}"))
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        checks.append(_check("Server", False, type(exc).__name__))
        ids = []
    model = cfg.get("model") or ""
    checks.append(_check("Model", bool(model) and model in ids, model or "not set"))
    if checks[0]["ok"] and model:
        t0 = time.monotonic()
        try:
            await _post(cfg, key, silence_wav())
            checks.append(_check("Transcribe", True, f"1 s of audio in {round((time.monotonic() - t0) * 1000)} ms"))
        except (SpeechError, httpx.HTTPError) as exc:
            checks.append(_check("Transcribe", False, str(exc) or type(exc).__name__))
    if await asyncio.to_thread(site_services.snapshot, TYPE) != row:
        return site_services.stale_probe(checks)
    return {
        "ok": all(c["ok"] for c in checks),
        "ms": round((time.monotonic() - started) * 1000),
        "checks": checks,
    }
