"""Site-wide text to speech: one OpenAI-compatible /v1/audio/speech server
(Speaches with Kokoro, ...) shared by every user, for a reply's Read aloud.

Off until the admin sets it up on /admin/sources#tts and its Test passes
(app/site_services.py). Text is cleaned for listening first: code blocks,
tables, URLs, hashes and long paths are not read out character by character."""

from __future__ import annotations

import asyncio
import json
import re
import time

import httpx

from . import db, site_services
from .sources import http_pool
from .sources.openai_compat import _v1

TYPE = "tts"
NAME = "Text to speech"
# What one request may read. shortcut: a longer reply is cut, not chunked;
# stream sentence chunks if long replies need to be read whole.
MAX_CHARS = 4_000
DEFAULT_VOICE = "af_heart"
VOICE_MAX = 80
VOICES_TTL = 600
_LANGUAGES = {"en-us": "English (US)", "en-gb": "English (UK)", "en": "English", "es": "Spanish", "fr": "French", "fr-fr": "French",
              "it": "Italian", "pt": "Portuguese", "pt-br": "Portuguese (Brazil)", "de": "German", "hi": "Hindi", "ja": "Japanese",
              "zh": "Chinese", "cmn": "Chinese"}
# Kokoro's own grades: these lead their language, the rest follow by name.
_BEST = ("af_heart", "af_bella", "am_michael", "am_fenrir", "am_puck", "af_sarah", "af_kore", "af_aoede", "bf_emma", "bm_george", "bm_fable", "bf_isabella")
_KOKORO = re.compile(r"[a-z][fm]_(\w+)")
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


_voices: dict[str, tuple[float, list[dict]]] = {}


async def voices(cfg: dict | None = None) -> list[dict]:
    """The server's voices, [{"id", "name", "group", "about"}], or [] when it
    lists none (/audio/voices is not OpenAI's: Speaches and others have it)."""
    cfg = cfg or await asyncio.to_thread(backend)
    if cfg is None:
        return []
    where = _v1(cfg["base_url"]) + "/audio/voices"
    at, known = _voices.get(where, (0.0, []))
    if at and time.monotonic() - at < (VOICES_TTL if known else 30):
        return known
    try:
        r, body = await site_services.fetch(_client(cfg, 10), "GET", where, seconds=10, limit=1_000_000,
                                            headers={"Authorization": f"Bearer {cfg['key']}"} if cfg["key"] else {})
        listed = json.loads(body)["voices"] if r.status_code == 200 else []
        found = [v for v in map(_voice, listed) if v]
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        found = known  # a busy server has not lost its voices
    order = {name: i for i, name in enumerate(_BEST)}
    found = sorted({v["id"]: v for v in found}.values(),
                   key=lambda v: (not v["group"].startswith("English"), v["group"] != "English (US)", v["group"], order.get(v["id"], 99), v["name"]))
    _voices.clear()  # one server
    _voices[where] = (time.monotonic(), found)
    return found


def _voice(entry) -> dict | None:
    entry = {"id": entry} if isinstance(entry, str) else entry
    if not isinstance(entry, dict):
        return None
    ident = entry.get("id") or entry.get("name")
    if not isinstance(ident, str) or not 0 < len(ident) <= VOICE_MAX:
        return None
    short = _KOKORO.fullmatch(ident)
    name = short[1].replace("_", " ").title() if short else str(entry.get("name") or ident)[:VOICE_MAX]
    language = str(entry.get("language") or "").lower()
    about = str(entry.get("description") or entry.get("gender") or "")[:120]
    return {"id": ident, "name": name, "group": _LANGUAGES.get(language, language.upper()[:20]), "about": about[:1].upper() + about[1:]}


def _saved(user_id: int) -> str:
    row = db.fetchone("SELECT voice FROM users WHERE id=?", (user_id,))
    return (row["voice"] or "") if row else ""


async def voice_for(user_id: int, cfg: dict) -> str:
    """The user's own pick while the server still has it, else the site's."""
    saved = await asyncio.to_thread(_saved, user_id)
    if saved and any(v["id"] == saved for v in await voices(cfg)):
        return saved
    return cfg.get("voice") or DEFAULT_VOICE


async def pick(user_id: int, voice: str) -> dict | None:
    """Make voice this user's, for calls and Read aloud. None: no such voice."""
    found = next((v for v in await voices() if v["id"] == voice), None)
    if found is not None:
        await asyncio.to_thread(db.execute, "UPDATE users SET voice=? WHERE id=?", (voice, user_id))
    return found


async def _post(cfg: dict, key: str, text: str, voice: str = "") -> tuple[bytes, str]:
    r, audio = await site_services.fetch(
        _client(cfg, 60), "POST", _v1(cfg["base_url"]) + "/audio/speech",
        seconds=REPLY_SECONDS, limit=REPLY_BYTES,
        headers={"Authorization": f"Bearer {key}"} if key else {},
        json={"model": cfg["model"], "voice": voice or cfg.get("voice") or DEFAULT_VOICE, "input": text, "response_format": "mp3"},
    )
    if r.status_code != 200:
        raise SpeechError(f"speech server returned HTTP {r.status_code}")
    kind = (r.headers.get("content-type") or "").split(";")[0].strip()
    if not audio or not kind.startswith("audio/"):
        raise SpeechError("speech server returned no audio")
    return audio, kind


async def synthesize(text: str, cfg: dict | None = None, user_id: int | None = None) -> tuple[bytes, str]:
    """(audio bytes, content type) for text, cleaned for listening, in the
    user's voice. cfg: a backend() a call already checked."""
    if cfg is None:
        cfg = await asyncio.to_thread(backend)
    if cfg is None:
        raise SpeechError("text to speech is off")
    said = spoken(text)
    if not said:
        raise SpeechError("nothing to read")
    return await _post(cfg, cfg["key"], said, await voice_for(user_id, cfg) if user_id else "")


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
