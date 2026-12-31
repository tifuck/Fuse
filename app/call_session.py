"""Call mode: one live voice conversation beside a chat (/chat/call,
app/web/call.py).

The caller talks to a companion, not to the working agent: each utterance is
transcribed, answered by the chat's own model in a request of its own
(app/call_brain.py) and spoken back. Nothing said reaches the chat, except an
instruction the caller clearly gave, which app/call_delivery.py hands to the
agent. Speech in both directions uses the site's own servers (app/speech.py,
app/tts.py), and only ones on a private address.

Audio, transcripts and the conversation live in memory for the call and are
never stored or logged."""

from __future__ import annotations

import asyncio
import io
import ipaddress
import logging
import math
import re
import socket
import time
import wave
from array import array
from collections import deque
from dataclasses import dataclass, field
from operator import mul
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from . import call_brain, call_context, call_delivery, chats, speech, tts
from .config import settings

logger = logging.getLogger(__name__)

RATE = 16_000
WINDOW_MS = 20
WINDOW_BYTES = RATE * 2 * WINDOW_MS // 1000
# A pause this long is transcribed at once. A finished sentence is answered
# then; one that trails off ("and then…") waits for HARD_PAUSE_MS.
SOFT_PAUSE_MS = 480
HARD_PAUSE_MS = 1300
# One request's audio, under speech.MAX_SECONDS: longer speech goes in parts.
PART_MS = 24_000
# Sound that never pauses for this many parts is music or a crowd: answer what
# was said instead of listening for ever.
PARTS_MAX = 3
HISTORY_MESSAGES = 24
HISTORY_CHARS = 12_000
WATCH_SECONDS = 5
# A dropped connection may come back to its conversation for this long: a phone
# suspends a paused call in the background.
KEEP_SECONDS = 30 * 60
KEEP_CALLS = 200
# Speaches unloads a model idle for 5 minutes, and loading both takes seconds:
# past this long unused they are woken before the caller needs them.
WARM_SECONDS = 240
# Phrases the client holds unplayed: it caps its queue, and an interruption
# wastes what was sent.
AHEAD_PHRASES = 4

_TRAILING = re.compile(
    r"(?:\b(?:and|but|or|so|because|the|a|an|to|of|with|for|if|then|um+|uh+|like|that|also)[.,…]*|,|…|\.\.\.|-)$", re.I)
# Sounds, not words: never a turn of their own.
_FILLER = re.compile(r"^(?:(?:u+h+m*|u+m+|e+r+m*|a+h+|e+h+|h+m+|m+)[\s.,!?…-]*)+$", re.I)
# Agreement without words: a turn only as the answer to a question.
_BACKCHANNEL = re.compile(r"^(?:(?:mhm+|uh[ -]?huh|mm+[ -]?hm+)[\s.,!?…-]*)+$", re.I)
_LETTERS = re.compile(r"^[a-z]\b(?:[\s.,!?…-]+[a-z]\b)?[\s.,!?…-]*$", re.I)
# A word this short is a cough or a click the transcriber made a word of.
BLIP_MS = 200
_HANG_UP = re.compile(r"^(?:okay |ok |please )?(?:hang up|end (?:the |this )?call)(?: now| please)?[\s.!]*$", re.I)
_QUIET = re.compile(r"^(?:okay |ok |please )?(?:stop talking|be quiet|shush)(?: now| please)?[\s.!]*$", re.I)

RECEIPTS = {
    "saved": "Saved for later.",
    "queued": "Queued.",
    "sent": "On it.",
    "steered": "Passed on.",
    "held": "It's on hold in the queue.",
}


def is_noise(text: str, voiced_ms: int = 1000, asked: bool = False) -> bool:
    """Whether a transcript is a stray sound and not something said. asked: the
    companion just asked something, so "b" or "mm-hm" may be the answer."""
    words = re.findall(r"\w+", text)
    if not words:
        return True
    if _BACKCHANNEL.match(text):
        return not asked
    if _FILLER.match(text):
        return True
    return not asked and bool(_LETTERS.match(text) or (len(words) == 1 and voiced_ms < BLIP_MS))


# --- availability ---------------------------------------------------------

_hosted: dict[str, tuple[float, bool]] = {}


def self_hosted(url: str) -> bool:
    """Whether every address of the URL's host is private: a call's audio
    must not leave for a public speech service. Unresolvable counts as public."""
    host = (urlsplit(url or "").hostname or "").strip()
    if not host:
        return False
    at, known = _hosted.get(host, (0.0, False))
    if at and time.monotonic() - at < 60:
        return known
    try:
        found = {info[4][0].split("%")[0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}
        ok = bool(found) and all(ipaddress.ip_address(ip).is_private for ip in found)
    except (OSError, ValueError):
        ok = False
    if len(_hosted) > 32:
        _hosted.clear()
    _hosted[host] = (time.monotonic(), ok)
    return ok


def backends() -> tuple[dict, dict] | None:
    """(speech to text, text to speech) settings a call can use, or None."""
    if not settings.call_enabled:
        return None
    heard, spoken = speech.backend(), tts.backend()
    if not heard or not spoken:
        return None
    return (heard, spoken) if self_hosted(heard["base_url"]) and self_hosted(spoken["base_url"]) else None


def available() -> bool:
    return backends() is not None


# --- listening ------------------------------------------------------------

class Ear:
    """Turns 16 kHz mono PCM16 into utterances. push() returns what happened:
    "start" (someone is speaking), "pause" (long enough to transcribe),
    "resume" (they went on), "end" (a pause no sentence spans), "part" (cut:
    transcribe this much, more follows)."""

    def __init__(self):
        self._levels: deque[float] = deque(maxlen=150)  # the last 3 s
        self._rest = b""
        self.reset()

    def reset(self) -> None:
        self._windows: deque[bytes] = deque()
        self._onset: deque[bool] = deque()
        self.active = False
        self.quiet_ms = self.voiced_ms = 0
        self._paused = self._ended = False

    def audio(self) -> bytes:
        return b"".join(self._windows)

    def push(self, data: bytes, *, over_playback: bool = False) -> list[str]:
        out: list[str] = []
        data = self._rest + data
        cut = len(data) - len(data) % WINDOW_BYTES
        self._rest = data[cut:]
        for at in range(0, cut, WINDOW_BYTES):
            out += self._window(data[at:at + WINDOW_BYTES], over_playback)
        return out

    def _window(self, window: bytes, over_playback: bool) -> list[str]:
        samples = array("h", window)
        level = math.sqrt(sum(map(mul, samples, samples)) / len(samples)) / 32768
        # Speech is what stands out from the room. Its quietest tenth is the
        # room even while someone talks, so a car or a fan never passes for
        # words that go on for ever.
        self._levels.append(level)
        room = sorted(self._levels)[len(self._levels) // 10] if len(self._levels) >= 50 else 0
        bar = max(0.0056, min(0.06, room * 2.2))
        if over_playback and not self.active:
            bar = max(0.02, bar * 1.5)  # what echo cancelling leaves of our own voice
        voiced = level > bar
        self._windows.append(window)
        if not self.active:
            span, need = (400, 240) if over_playback else (300, 140)
            self._onset.append(voiced)
            while len(self._onset) * WINDOW_MS > span:
                self._onset.popleft()
            while len(self._windows) * WINDOW_MS > 400:  # keep the first word's start
                self._windows.popleft()
            if sum(self._onset) * WINDOW_MS < need:
                return []
            self.active, self.quiet_ms = True, 0
            self.voiced_ms = sum(self._onset) * WINDOW_MS
            return ["start"]
        self.quiet_ms = 0 if voiced else self.quiet_ms + WINDOW_MS
        self.voiced_ms += WINDOW_MS if voiced else 0
        out = []
        if voiced and self._paused:
            self._paused = self._ended = False
            out.append("resume")
        if self.quiet_ms >= SOFT_PAUSE_MS and not self._paused:
            self._paused = True
            out.append("pause")
        if self.quiet_ms >= HARD_PAUSE_MS and not self._ended:
            self._ended = True
            out.append("end")
        if not self._paused and len(self._windows) * WINDOW_MS >= PART_MS:
            out.append("part")
        return out

    def take(self) -> bytes:
        """The audio so far, leaving the utterance open."""
        audio = self.audio()
        self._windows.clear()
        return audio


def wav(pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(RATE)
        w.writeframes(pcm)
    return buf.getvalue()


# --- the conversation -----------------------------------------------------

@dataclass
class Memory:
    """What outlives one connection of a call."""
    thread_id: str | None
    binding: dict
    history: list[dict] = field(default_factory=list)
    # Said, but neither answered nor acted on: it joins the next utterance.
    carry: str = ""

    def add(self, said: str, answered: str, handoff: dict | None = None, cut: bool = False) -> None:
        self.history += [{"role": "user", "content": said},
                         {"role": "assistant", "content": answered, "handoff": handoff, "cut": cut}]
        while len(self.history) > HISTORY_MESSAGES or sum(
                len(m["content"]) + len((m.get("handoff") or {}).get("instruction", "")) for m in self.history) > HISTORY_CHARS:
            if len(self.history) <= 2:
                break
            del self.history[:2]


_kept: dict[tuple[int, str], tuple[float, Memory]] = {}


def keep(user_id: int, call_id: str, memory: Memory) -> None:
    now = time.monotonic()
    for key in [k for k, (at, _) in _kept.items() if now - at > KEEP_SECONDS]:
        del _kept[key]
    while len(_kept) >= KEEP_CALLS:
        del _kept[next(iter(_kept))]
    _kept[(user_id, call_id)] = (now, memory)


def recall(user_id: int, call_id: str) -> Memory | None:
    at, memory = _kept.pop((user_id, call_id), (0.0, None))
    return memory if memory is not None and time.monotonic() - at <= KEEP_SECONDS else None


def forget_user(user_id: int) -> None:
    for key in [k for k in _kept if k[0] == user_id]:
        del _kept[key]


class Phrase:
    def __init__(self, text: str, audio: asyncio.Task):
        self.text, self.audio = text, audio
        self.id: int | None = None  # set while the client holds it
        self.heard = False


class Reply:
    """One answer, from the caller's words to the last phrase they heard."""

    def __init__(self, text: str, sample: bool = False):
        self.text = text
        self.sample = sample  # a voice introducing itself
        self.news = ""  # what happened, when it answers no words of the caller's
        self.phrases: list[Phrase] = []
        self.done = False
        self.dismissed = False  # told to be quiet: its question is not asked again
        self.changed = asyncio.Event()
        self.tasks: list[asyncio.Task] = []
        self.delivery: asyncio.Task | None = None
        self.handoff: dict | None = None  # {when, instruction, result}, for the conversation

    @property
    def playing(self) -> bool:
        return any(p.id is not None and not p.heard for p in self.phrases)


# A handoff in flight finishes even when its call has gone.
_deliveries: set[asyncio.Task] = set()


class Call:
    """`send(message, audio=None)` puts one JSON message on the wire, with the
    binary message that belongs to it right behind."""

    def __init__(self, user: dict, start: dict, memory: Memory, send, *, allow=lambda: True):
        self.user, self.start, self.memory = user, start, memory
        self._send, self._allow = send, allow
        self.ear = Ear()
        self.paused = bool(start.get("paused"))
        self.reply: Reply | None = None
        self.ended = asyncio.Event()
        self.last_voice = time.monotonic()
        self._free = asyncio.Event()  # clear while the caller talks over a reply
        self._free.set()
        self._hard = asyncio.Event()
        self._turn = 0  # changes whenever a pending transcript goes stale
        self._parts: list[asyncio.Task] = []
        self._hearing: asyncio.Task | None = None
        self._listening: set[asyncio.Task] = set()
        self._dropping: set[asyncio.Task] = set()
        self._warming: asyncio.Task | None = None
        self._speech_used = -math.inf
        self._closed = False
        self._audio_id = 0
        self._tts = asyncio.Semaphore(2)
        self._stt = asyncio.Semaphore(2)
        self._waiting = False  # what was last seen of the agent
        self._working = False  # its result has not been told yet
        self._saying = asyncio.Lock()

    # -- lifecycle --

    async def open(self) -> None:
        """Raises chats.ChatValidationError when the chat cannot be called."""
        self._noted(await self._snapshot())
        await self._send({"type": "ready"})
        if self.memory.thread_id and self.memory.thread_id != self.start.get("thread_id"):
            await self._send({"type": "bound", "thread_id": self.memory.thread_id})
        await self._state("paused" if self.paused else "listening")
        if not self.paused:
            self._warm()

    def _warm(self) -> None:
        if time.monotonic() - self._speech_used < WARM_SECONDS or (self._warming and not self._warming.done()):
            return
        self._speech_used = time.monotonic()

        async def wake():
            found = await asyncio.to_thread(backends)
            if found is not None:  # a failure shows when the words come
                await asyncio.gather(speech.transcribe(speech.silence_wav(), found[0]), tts.synthesize("Ready.", found[1], self.user["id"]),
                                     return_exceptions=True)

        self._warming = asyncio.create_task(wake())

    async def close(self) -> None:
        self._closed = True
        if self._warming is not None:
            self._warming.cancel()
        self._stale()
        await self._drop()

    async def _state(self, state: str) -> None:
        await self._send({"type": "state", "state": state})

    async def _snapshot(self) -> dict:
        return await asyncio.to_thread(call_context.snapshot, self.user["id"], self.memory.thread_id, self.memory.binding)

    def _noted(self, now: dict) -> None:
        self._waiting = bool(now.get("waiting"))
        self._working = self._working or bool(now.get("root_id"))

    def _model(self, now: dict) -> str:
        # A blank chat's model is the one picked, not its project's default.
        picked = self.start.get("model") or ""
        return (now.get("model") or picked) if now.get("pk") is not None else (picked or now.get("model") or "")

    # -- what the client sends --

    async def control(self, message: dict) -> None:
        kind = message.get("type")
        if kind == "heard":
            self._heard(message.get("id"))
        elif kind == "interrupt":
            await self._silence()
        elif kind == "pause" and not self.paused:
            self.paused = True
            self._stale()
            await self._silence()
            await self._state("paused")
        elif kind == "bind" and self.memory.thread_id is None and isinstance(message.get("thread_id"), str):
            await self._bind(message["thread_id"])
        elif kind == "resume" and self.paused:
            self.paused = False
            self.last_voice = time.monotonic()
            await self._state("listening")
            self._warm()
        elif kind == "end":
            self.ended.set()

    async def _bind(self, thread_id: str) -> None:
        """The chat the page made from the blank one this call began in."""
        try:
            now = await asyncio.to_thread(call_context.snapshot, self.user["id"], thread_id, self.memory.binding)
        except chats.ChatValidationError as exc:
            await self._send({"type": "error", "text": str(exc.detail)[:300]})
            self.ended.set()
            return
        if self.memory.thread_id is None:
            self.memory.thread_id = thread_id
            self._noted(now)

    async def audio(self, data: bytes) -> None:
        if self.paused:
            return
        for event in self.ear.push(data, over_playback=bool(self.reply and self.reply.playing)):
            if event == "start":
                self.last_voice = time.monotonic()
                self._warm()
                await self._hold()
            elif event == "part":
                pcm = self.ear.take()
                if pcm:
                    self._parts.append(asyncio.create_task(self._transcribe(pcm)))
                if len(self._parts) >= PARTS_MAX:
                    self._hard.set()
                    self._hear(b"")
            elif event == "pause":
                self._hard.clear()
                self._hear(self.ear.audio())
            elif event == "resume":
                self._turn += 1
                if self._hearing is not None:
                    self._hearing.cancel()
            elif event == "end":
                self._hard.set()

    # -- hearing --

    def _stale(self) -> None:
        self._turn += 1
        self.ear.reset()
        for task in (*self._listening, *self._parts):
            if task is not asyncio.current_task():
                task.cancel()
        self._hearing, self._parts = None, []

    def _hear(self, pcm: bytes) -> None:
        self._turn += 1
        self._hearing = asyncio.create_task(self._listen(self._turn, pcm, self.ear.voiced_ms))
        self._listening.add(self._hearing)
        self._hearing.add_done_callback(self._listening.discard)

    async def _transcribe(self, pcm: bytes) -> str:
        if not pcm:
            return ""
        found = await asyncio.to_thread(backends)
        if found is None:
            raise speech.SpeechError("speech is off")
        self._speech_used = time.monotonic()
        async with self._stt:
            return await speech.transcribe(wav(pcm), found[0])

    async def _listen(self, turn: int, pcm: bytes, voiced_ms: int) -> None:
        try:
            # Shielded: going on after a pause drops this try, not the parts.
            words = [await asyncio.shield(part) for part in list(self._parts)] + [await self._transcribe(pcm)]
            text = " ".join(w for w in words if w).strip()
            if turn == self._turn and _TRAILING.search(text):
                await self._hard.wait()
            if turn != self._turn:
                return
            # From here the words are ours: what is said next is a new turn.
            self._turn += 1
            self._parts = []
            self.ear.reset()
            await self._said(text, voiced_ms)
        except asyncio.CancelledError:
            raise
        except (speech.SpeechError, httpx.HTTPError) as exc:
            logger.warning("Call transcription failed: %s", type(exc).__name__)
            if turn == self._turn:  # these words only: an earlier turn may still be at work
                self._turn += 1
                self._parts = []
                self.ear.reset()
            await self._release()
            await self._send({"type": "notice", "text": "Could not hear that. Say it again."})
        except Exception:
            logger.exception("Call turn failed")
            await self._release()

    async def _said(self, text: str, voiced_ms: int) -> None:
        async with self._saying:
            if not (self.paused or self._closed):
                await self._respond(text, voiced_ms)

    def _asked(self) -> bool:
        """Whether the companion's last words were a question."""
        if self.reply is not None:
            last = self.reply.phrases[-1].text if self.reply.done and self.reply.phrases else ""
        else:
            last = self.memory.history[-1]["content"] if self.memory.history else ""
        return last.rstrip().endswith(("?", "？"))

    async def _respond(self, text: str, voiced_ms: int) -> None:
        text = await asyncio.to_thread(call_brain.safe_text, self.user["id"], text)
        if is_noise(text, voiced_ms, self._asked()):
            await self._release()  # go on talking, or listening
            return
        self.last_voice = time.monotonic()
        await self._send({"type": "caption", "role": "user", "text": text})
        if _HANG_UP.match(text):
            self.ended.set()
            return
        await self._drop()
        if self.paused or self._closed:  # while a handoff was finishing
            return
        if _QUIET.match(text):
            self.memory.carry = ""
            await self._state("listening")
            return
        if not self._allow():
            await self._send({"type": "notice", "text": "Too many requests. Wait a moment."})
            await self._state("listening")
            return
        await self._state("thinking")
        text = f"{self.memory.carry} {text}".strip()[-6000:]
        self.memory.carry = ""
        self._answer(Reply(text), self._think)

    # -- answering --

    def _answer(self, reply: Reply, work) -> None:
        self.reply = reply
        reply.tasks = [asyncio.create_task(work(reply)), asyncio.create_task(self._speak(reply))]

    def _say(self, reply: Reply, text: str) -> None:
        if not tts.spoken(text):
            return
        reply.phrases.append(Phrase(text, asyncio.create_task(self._synthesize(text))))
        reply.changed.set()

    async def _synthesize(self, text: str) -> bytes:
        async with self._tts:
            found = await asyncio.to_thread(backends)
            if found is None:
                raise tts.SpeechError("speech is off")
            return (await tts.synthesize(text, found[1], self.user["id"]))[0]

    async def _think(self, reply: Reply) -> None:
        try:
            now = await self._snapshot()
            self._noted(now)
            async for kind, value in call_brain.respond(self.user, self._model(now), now["context"], self.memory.history, reply.text):
                if kind == "say":
                    self._say(reply, value)
                    continue
                if kind == "steer" and not now.get("root_id"):
                    kind = "queue"  # nothing is running: it starts now
                # The caller may be adding to it: wait until they are not.
                await self._free.wait()
                if now.get("pk") is None and self.memory.thread_id is not None:
                    now = await self._snapshot()  # typing made the chat meanwhile
                    kind = "queue" if kind == "steer" and not now.get("root_id") else kind
                reply.delivery = asyncio.create_task(self._deliver(reply, now, kind, value))
                _deliveries.add(reply.delivery)
                reply.delivery.add_done_callback(_deliveries.discard)
                self._say(reply, await asyncio.shield(reply.delivery))
                break
        except asyncio.CancelledError:
            raise
        except chats.ChatValidationError as exc:
            await self._send({"type": "notice", "text": str(exc.detail)[:300]})
            self._say(reply, "I can't reach this chat right now.")
        except call_brain.Refused as exc:
            await self._send({"type": "notice", "text": str(exc)})
            self._say(reply, "The model refused that. See the screen.")
        except Exception as exc:
            logger.warning("Call reply failed: %s", type(exc).__name__)
            self._say(reply, "The model didn't answer. Try again.")
        finally:
            reply.done = True
            reply.changed.set()

    async def _deliver(self, reply: Reply, now: dict, mode: str, text: str) -> str:
        """Hand one instruction to the agent; returns what to tell the caller."""
        chosen = {k: self.start.get(k) for k in ("model", "tools", "context", "reasoning_effort", "memory_off")}
        if now.get("pk") is not None:
            # The chat's saved settings are newer than the call's.
            chosen.update(tools=None, context=None)
            if now.get("model") and now["model"] != chosen["model"]:
                chosen.update(model=now["model"], reasoning_effort=None)
        chosen.update(self.memory.binding)
        if mode == "steer" and now.get("waiting"):
            await self._send({"type": "notice", "text": "Not sent: the agent is waiting for your answer in the chat."})
            reply.handoff = {"when": mode, "instruction": text, "result": "Not sent: the agent is waiting for the caller's answer in the chat."}
            return "It's waiting for your answer in the chat first."
        delivery_id = f"call-{uuid4()}"
        try:
            for attempt in (1, 2):
                try:
                    out = await call_delivery.deliver(self.user["id"], now, chosen, mode, text, delivery_id)
                    break
                except chats.ChatValidationError:
                    raise
                except Exception:
                    # The same id: what the first try did is found, not redone.
                    if attempt == 2:
                        raise
                    await asyncio.sleep(0.3)
        except chats.ChatValidationError as exc:
            await self._send({"type": "notice", "text": f"Not sent: {str(exc.detail)[:300]}"})
            reply.handoff = {"when": mode, "instruction": text, "result": f"Not sent: {str(exc.detail)[:300]}"}
            return "I couldn't send that. See the screen."
        except Exception:
            logger.exception("Call handoff failed")
            await self._send({"type": "notice", "text": "Could not confirm the handoff. Check the chat."})
            reply.handoff = {"when": mode, "instruction": text, "result": "Unknown: it could not be confirmed."}
            return "I'm not sure that went through. Check the chat."
        if self.memory.thread_id != out["thread_id"]:
            self.memory.thread_id = out["thread_id"]
            await self._send({"type": "bound", "thread_id": out["thread_id"]})
        if out["status"] in ("queued", "sent", "steered"):
            self._working = True
        await self._send({"type": "notice"})  # no words: the page shows the message itself
        reply.handoff = {"when": mode, "instruction": text, "result": RECEIPTS[out["status"]]}
        return RECEIPTS[out["status"]]

    async def _speak(self, reply: Reply) -> None:
        failed = False
        try:
            while True:
                await self._free.wait()
                reply.changed.clear()
                phrase = next((p for p in reply.phrases if p.id is None and not p.heard), None)
                if phrase is None:
                    if reply.done and not reply.playing:
                        return await self._finish(reply)
                    if reply.done:
                        await self._state("listening")
                    await reply.changed.wait()
                    continue
                if sum(p.id is not None and not p.heard for p in reply.phrases) >= AHEAD_PHRASES:
                    await reply.changed.wait()
                    continue
                try:
                    audio = await phrase.audio
                except (tts.SpeechError, httpx.HTTPError) as exc:
                    logger.warning("Call speech failed: %s", type(exc).__name__)
                    phrase.heard = True  # the caption carries it
                    if not failed:
                        failed = True
                        await self._send({"type": "notice", "text": "The voice is not answering. Replies show as captions.", "captions": True})
                    await self._send({"type": "caption", "role": "assistant", "text": phrase.text})
                    continue
                if not self._free.is_set():
                    continue
                self._audio_id += 1
                phrase.id = self._audio_id
                # Audio first, with nothing awaited since the check above: an
                # interruption is then always behind it on the wire.
                await self._send({"type": "audio", "id": phrase.id}, audio)
                if phrase.id is not None:
                    await self._send({"type": "caption", "role": "assistant", "text": phrase.text})
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Call playback failed")
            self.ended.set()

    async def _finish(self, reply: Reply) -> None:
        self._remember(reply)
        if self.reply is reply:
            self.reply = None
        if not self.paused:
            await self._state("listening")

    def _heard(self, audio_id) -> None:
        if self.reply is None or type(audio_id) is not int:
            return
        for phrase in self.reply.phrases:
            if phrase.id == audio_id:
                phrase.heard = True
        self.reply.changed.set()

    def _remember(self, reply: Reply, cut: bool = False) -> None:
        heard = " ".join(p.text for p in reply.phrases if p.heard)
        if reply.news and heard:
            self.memory.add(reply.news, heard)
        elif reply.text and (heard or reply.handoff):
            self.memory.add(reply.text, heard, reply.handoff, cut and reply.handoff is None)
        elif reply.text and not reply.dismissed:
            self.memory.carry = reply.text

    # -- being talked over --

    async def _hold(self) -> None:
        """The caller started speaking: be quiet, but keep the reply until
        their words show it was meant."""
        self._free.clear()
        reply = self.reply
        if reply is None:
            return
        playing = reply.playing
        for phrase in reply.phrases:
            if not phrase.heard:
                phrase.id = None  # said again if this was only a noise
        if playing:
            await self._send({"type": "interrupt"})

    async def _release(self) -> None:
        self._free.set()
        if self.reply is not None:
            self.reply.changed.set()
        elif not self.paused:
            await self._state("listening")

    def _let_go(self) -> None:
        """Give up the current reply. A handoff already on its way is kept."""
        reply, self.reply = self.reply, None
        if reply is not None:
            # A task of its own: a pause meanwhile must not forget what was handed over.
            task = asyncio.create_task(self._put_down(reply))
            self._dropping.add(task)
            task.add_done_callback(self._dropping.discard)
        if not self.ear.active:  # else they are speaking again already
            self._free.set()

    async def _drop(self) -> None:
        """Let go, and wait until what was said and handed over is remembered."""
        self._let_go()
        if self._dropping:
            await asyncio.shield(asyncio.gather(*self._dropping, return_exceptions=True))

    async def _put_down(self, reply: Reply) -> None:
        cut = not reply.done
        pending = [*reply.tasks, *(p.audio for p in reply.phrases)]
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if reply.delivery is not None:
            await asyncio.gather(asyncio.shield(reply.delivery), return_exceptions=True)
        self._remember(reply, cut)

    async def _silence(self) -> None:
        """Stop talking now: nothing here waits for a handoff to finish."""
        reply = self.reply
        if reply is not None:
            reply.dismissed = True
        self._let_go()
        self.memory.carry = ""
        if reply is not None:
            await self._send({"type": "interrupt"})
            if not self.paused:
                await self._state("listening")

    async def sample(self, name: str) -> None:
        """The caller picked another voice: let them hear it, unless someone
        is talking (the next words are in it anyway)."""
        async with self._saying:
            sampling = self.reply is not None and self.reply.sample
            if (self.reply is not None and not sampling) or self.ear.active or self.paused or self._closed:
                return
            if sampling:  # trying one after another
                await self._silence()

            async def say(reply):
                self._say(reply, f"Hi, this is {name}.")
                reply.done = True

            self._answer(Reply("", sample=True), say)

    # -- the agent's news --

    async def watch(self) -> None:
        """Tell how the agent's work came out, or that it needs an answer;
        nothing else is volunteered."""
        while True:
            await asyncio.sleep(min(WATCH_SECONDS, 2) if self._working else WATCH_SECONDS)
            if self.paused or self.memory.thread_id is None:
                continue
            try:
                now = await self._snapshot()
            except chats.ChatValidationError as exc:
                await self._send({"type": "error", "text": str(exc.detail)[:300]})
                self.ended.set()
                return
            except Exception:
                logger.exception("Call watch failed")
                continue
            async with self._saying:
                if self.reply is not None or self.ear.active or self.paused or self._closed:
                    continue  # told on a later look: nothing is noted yet
                asks = now.get("waiting") and not self._waiting
                finished = self._working and not now.get("root_id")
                self._noted(now)
                if not asks and not finished:
                    continue
                reply = Reply("")
                reply.news = "[The agent needs an answer in the chat.]" if asks else "[The agent finished its work.]"
                self._working = self._working and not finished
                self._answer(reply, lambda reply, asks=asks, now=now: self._tell(reply, asks, now))

    async def _tell(self, reply: Reply, asks: bool, now: dict) -> None:
        try:
            if asks:
                self._say(reply, "The agent needs your answer in the chat.")
                return
            async for kind, value in call_brain.respond(self.user, self._model(now), now["context"], self.memory.history, "", report=True):
                if kind == "say":
                    self._say(reply, value)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Call report failed: %s", type(exc).__name__)
            self._say(reply, "The agent is done.")
        finally:
            reply.done = True
            reply.changed.set()
