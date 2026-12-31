"""Site-wide text to speech: one OpenAI-compatible /v1/audio/speech server
(Speaches with Kokoro, ...) shared by every user, for a reply's Read aloud.

Off until the admin sets it up on /admin/sources#tts and its Test passes
(app/site_services.py). Text is cleaned for listening first: code blocks,
tables, URLs, hashes and long paths are not read out character by character."""

from __future__ import annotations

import asyncio
import re
import time

import httpx

from . import site_services
from .sources import http_pool
from .sources.openai_compat import _v1

TYPE = "tts"
NAME = "Text to speech"
# What one request may read. shortcut: a longer reply is cut, not chunked;
# stream sentence chunks if long replies need to be read whole.
MAX_CHARS = 4_000
DEFAULT_VOICE = "af_heart"
# A whole reply: MAX_CHARS is about 5 minutes of speech, which a slow server
# streams as it goes (14 MB if it ignores mp3 and sends WAV).
REPLY_SECONDS = 180
REPLY_BYTES = 32_000_000


class SpeechError(Exception):
    pass


_FENCE = re.compile(r"^[ \t]*(```|~~~)[^\n]*\n.*?(?:^[ \t]*\1[ \t]*$|\Z)", re.S | re.M)
_DETAILS = re.compile(r"<details\b.*?</details>", re.S | re.I)
_TABLE = re.compile(r"(?:^[ \t]*\|.*\|[ \t]*$\n?)+", re.M)
# These run on the event loop over text a user posts. Each is written so one
# long run of a character cannot cost its square: a token is tried from its
# start only, a link's text holds no [, a tag no <, emphasis is one phrase.
_IMAGE = re.compile(r"!\[[^\]\[]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]\[]+)\]\([^)]*\)")
_INLINE = re.compile(r"`([^`\n]+)`")
_URL = re.compile(r"\bhttps?://(?:www\.)?([^/\s)>\]]+)[^\s)>\]]*", re.I)
_PATH = re.compile(r"(?<![\w.@-])(?:~|\.{1,2})?(?:/?[\w.@-]+)?(?:/[\w.@-]+)+/?")
_HASHY = re.compile(r"\b(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|[0-9a-f]{12,}|(?<![A-Za-z0-9+/_=-])(?=[A-Za-z0-9+/_=-]*\d)(?=[A-Za-z0-9+/_=-]*[A-Za-z])[A-Za-z0-9+/_=-]{24,})\b")
_TAG = re.compile(r"</?[a-zA-Z][^<>]*>")
_ALERT = re.compile(r"^[ \t]*>[ \t]*\[!(?:NOTE|TIP|IMPORTANT|WARNING|CAUTION)\][ \t]*$", re.M)
_MARKS = re.compile(r"^\s{0,3}(?:#{1,6}\s+|>\s?|[-*+]\s+|\d+[.)]\s+)", re.M)
_EMPHASIS = re.compile(r"(\*\*|__|\*|_|~~)(?=\S)(.{1,300}?)(?<=\S)\1")
# What spoken() reads: it keeps MAX_CHARS, and the rest of a long text is cut unread.
RAW_CHARS = 20_000


def _path(match: re.Match) -> str:
    text = match.group(0).rstrip("/")
    return text.rsplit("/", 1)[-1] or text


def _inline(match: re.Match) -> str:
    """Short code reads as a word (a path as its file name); a long one is dropped."""
    body = match.group(1).strip()
    if "/" in body and " " not in body:
        return _path(re.match(r".*", body))
    return body if len(body) <= 32 and not _HASHY.search(body) else ""


def spoken(text: str) -> str:
    """Markdown as a listener should hear it."""
    out = _FENCE.sub("\nCode block omitted.\n", (text or "")[:RAW_CHARS])
    out = _DETAILS.sub("\n", out)
    out = _TABLE.sub("\nTable omitted.\n", out)
    out = _IMAGE.sub("", out)
    out = _LINK.sub(r"\1", out)
    out = _INLINE.sub(_inline, out)
    out = _URL.sub(r"\1", out)
    out = _PATH.sub(_path, out)
    out = _HASHY.sub("", out)
    out = _TAG.sub("", out)
    out = _ALERT.sub("", out)
    out = _MARKS.sub("", out)
    out = _EMPHASIS.sub(r"\2", out)
    out = re.sub(r"[^\S\n]+", " ", out)
    out = re.sub(r"\s*\n\s*", "\n", out).strip()
    return out[:MAX_CHARS]


def backend() -> dict | None:
    return site_services.live(TYPE, tested=True)


def available() -> bool:
    return backend() is not None


def ensure_source() -> int:
    return site_services.ensure(TYPE, NAME)


def admin_view() -> dict:
    return site_services.admin_view(TYPE, NAME)


def save(*, base_url: str, model: str, voice: str, api_key: str, verify: bool, enabled: bool) -> None:
    site_services.save(TYPE, NAME, base_url=base_url, model=model, api_key=api_key, verify=verify, enabled=enabled,
                       extra={"voice": voice})


def _client(cfg: dict, timeout: float) -> httpx.AsyncClient:
    """The shared client for these settings. Never close it."""
    return http_pool.client(timeout, verify=bool(cfg.get("verify", 1)))


async def _post(cfg: dict, key: str, text: str) -> tuple[bytes, str]:
    r, audio = await site_services.fetch(
        _client(cfg, 60), "POST", _v1(cfg["base_url"]) + "/audio/speech",
        seconds=REPLY_SECONDS, limit=REPLY_BYTES,
        headers={"Authorization": f"Bearer {key}"} if key else {},
        json={"model": cfg["model"], "voice": cfg.get("voice") or DEFAULT_VOICE, "input": text, "response_format": "mp3"},
    )
    if r.status_code != 200:
        raise SpeechError(f"speech server returned HTTP {r.status_code}")
    kind = (r.headers.get("content-type") or "").split(";")[0].strip()
    if not audio or not kind.startswith("audio/"):
        raise SpeechError("speech server returned no audio")
    return audio, kind


async def synthesize(text: str, cfg: dict | None = None) -> tuple[bytes, str]:
    """(audio bytes, content type) for text, cleaned for listening. cfg: a
    backend() a call already checked."""
    if cfg is None:
        cfg = await asyncio.to_thread(backend)
    if cfg is None:
        raise SpeechError("text to speech is off")
    said = spoken(text)
    if not said:
        raise SpeechError("nothing to read")
    return await _post(cfg, cfg["key"], said)


async def probe() -> dict:
    """The admin Test button: reach the server, speak one sentence. Passing
    turns Read aloud on for everyone (with Enabled ticked)."""
    started = time.monotonic()
    found = await asyncio.to_thread(site_services.snapshot, TYPE)
    cfg = site_services.cfg(found)
    if not found or not cfg.get("base_url") or not cfg.get("model"):
        return {"ok": False, "error": "Save a base URL and a model first.", "checks": []}
    key = site_services.snapshot_key(found)
    checks = []
    t0 = time.monotonic()
    try:
        audio, kind = await _post(cfg, key, "Read aloud is ready.")
        checks.append(site_services.check("Speak", True, f"{len(audio) // 1024} KB of {kind} in {round((time.monotonic() - t0) * 1000)} ms"))
    except (SpeechError, httpx.HTTPError) as exc:
        checks.append(site_services.check("Speak", False, str(exc) or type(exc).__name__))
    ok = all(c["ok"] for c in checks)
    if not await asyncio.to_thread(site_services.mark_tested, TYPE, ok, expected=found):
        return site_services.stale_probe(checks)
    checks.append(site_services.check("Read aloud", ok, "on for every user" if ok and found["enabled"] else
                                      ("tested, but off; tick Enabled, save, then Test again" if ok else "stays off until a Test passes")))
    return {"ok": ok, "ms": round((time.monotonic() - started) * 1000), "checks": checks}
