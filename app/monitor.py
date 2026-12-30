"""Line-oriented watch helpers for the monitor tool.

A monitor is a background job that turns stdout (or WebSocket text) into
batched <monitor_event> envelopes. Stderr is retained and never emitted as
events. Callers still own process lifecycle in command_jobs.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import time
from urllib.parse import urlparse, urlunparse

import regex

logger = logging.getLogger(__name__)

BATCH_S = 0.2
MATCH_TIMEOUT_S = 0.05
# One worker turn shares this budget, even for a burst of tiny chunks.
FEED_MATCH_BUDGET_S = 0.1
MAX_QUEUED_CHARS = 262_144
DEFAULT_TIMEOUT_MS = 300_000
MAX_TIMEOUT_MS = 1_800_000
DEFAULT_MAX_EVENTS = 1
MAX_MAX_EVENTS = 50
MAX_PENDING_EVENTS = 64
MAX_BATCH_LINES = 40
FIREHOSE_WINDOW_S = 2.0
FIREHOSE_MAX = 8
ERR_TAIL_CHARS = 4_000
# Displayed lines and buffered logical lines have separate bounds.
MAX_LINE_CHARS = 2_000
MAX_MATCH_TEXT = 16_000  # shared across the watch's requested matches, excluding framing
MAX_MATCH_LINE_CHARS = 65_536
_WS_SCHEMES = ("ws", "wss")
EVENT_ID_RE = re.compile(r'<monitor_event id="([^"]+)" seq="(\d+)"')
RESULT_ID_RE = re.compile(r'<(?:command_result|monitor_result) id="([^"]+)"')


def deadline_ms(raw) -> int:
    if raw is None or raw == "":
        return DEFAULT_TIMEOUT_MS
    try:
        val = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_TIMEOUT_MS
    if val <= 0:
        return DEFAULT_TIMEOUT_MS
    if val < 1000:
        val = val * 1000
    return max(1_000, min(val, MAX_TIMEOUT_MS))


def max_events(raw) -> int:
    if raw is None or raw == "":
        return DEFAULT_MAX_EVENTS
    try:
        val = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_MAX_EVENTS
    if val <= 0:
        return DEFAULT_MAX_EVENTS
    return max(1, min(val, MAX_MAX_EVENTS))


_BATCH_NOTE = re.compile(
    r"… \d+ (?:more lines in this batch omitted|lines not checked: (?:the pattern was too slow for this output|line or pattern exceeded processing limits))"
)


def is_batch_note(line: str) -> bool:
    """A note LineBatcher appends to a batch, not a matched output line."""
    return _BATCH_NOTE.fullmatch(str(line)) is not None


# regex compiles a counted repeat by copying what it repeats, so 26 characters,
# (?:(?:a{1000}){1000}){1000}, are gigabytes of memory. A pattern may be this
# long and may expand to this many pieces (about 300 bytes each).
PATTERN_CHARS = 2000
PATTERN_PIECES = 50_000
_COUNTED = re.compile(r"\{(\d*)(?:,(\d*))?\}")


def _pieces(text: str) -> int:
    """About how many pieces the pattern compiles to: each character one, a
    group the sum of its own, a counted repeat that many copies of what it follows."""
    sizes, last, i = [0], 0, 0
    while i < len(text):
        ch = text[i]
        counted = _COUNTED.match(text, i) if ch == "{" else None
        if counted and (counted[1] or counted[2]):
            times = max(int(counted[2] or counted[1] or 1), 1)
            sizes[-1] += last * (times - 1)
            last *= times
            i = counted.end()
            continue
        if ch == "(":
            sizes.append(0)
        elif ch == ")" and len(sizes) > 1:
            last = sizes.pop() + 1
            sizes[-1] += last
        else:
            if ch == "\\":
                i += 1
            elif ch == "[":
                # A set is one piece; ] first in it (after any ^), or escaped, is a member.
                end = i + 1
                if text.startswith("^", end):
                    end += 1
                if text.startswith("]", end):
                    end += 1
                while end < len(text) and text[end] != "]":
                    end += 2 if text[end] == "\\" else 1
                i = end
            last = 1
            sizes[-1] += 1
        if sizes[0] > PATTERN_PIECES or last > PATTERN_PIECES:
            break
        i += 1
    return max(sum(sizes), last)


def compile_pattern(raw: str):
    text = str(raw or "")
    if not text.strip():
        return None
    if len(text) > PATTERN_CHARS:
        raise ValueError(f"monitor pattern is over {PATTERN_CHARS} characters")
    if _pieces(text) > PATTERN_PIECES:
        raise ValueError("monitor pattern repeats too much: its counted repeats ({n}) multiply to too large a pattern; "
                         "use * or + instead")
    try:
        return regex.compile(text)
    except regex.error:
        raise ValueError("invalid monitor pattern") from None


def matching_lines(text: str, pattern) -> list[str]:
    """A probe needs a complete scan: unchecked output isn't a negative match."""
    deadline = time.monotonic() + FEED_MATCH_BUDGET_S
    lines = [line for line in text.splitlines() if _match_start(line, pattern, deadline) is not None]
    if time.monotonic() > deadline:
        raise TimeoutError
    return lines


def _match_start(line: str, pattern, deadline: float | None = None) -> int | None:
    text = str(line or "")
    if not text.strip():
        return None
    if pattern is None:
        return 0
    timeout = MATCH_TIMEOUT_S
    if deadline is not None:
        timeout = min(timeout, deadline - time.monotonic())
        if timeout <= 0:
            raise TimeoutError
    match = pattern.search(text, timeout=timeout)
    return match.start() if match else None


def _resolves_public(host: str, port: int | None) -> bool:
    """True only when every DNS answer for host is globally routable.

    Name-based checks alone let a hostname pointing at a private address
    reach internal services from the server; the answers must be checked too.
    """
    from .search.ssrf import _is_global

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    seen = False
    for info in infos:
        addr = str(info[4][0]).split("%", 1)[0]
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            return False
        seen = True
        if not _is_global(ip):
            return False
    return seen


def public_ws_url(raw: str) -> str:
    from .search.ssrf import _netloc, is_blocked_host

    url = str(raw or "").strip()
    if not url or len(url) > 2000:
        return ""
    try:
        parsed = urlparse(url)
        port = parsed.port
    except Exception:
        return ""
    if parsed.scheme not in _WS_SCHEMES:
        return ""
    if parsed.username or parsed.password:
        return ""
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or is_blocked_host(host):
        return ""
    if port not in (None, 80, 443):
        return ""
    if not _resolves_public(host, 443 if parsed.scheme == "wss" else 80):
        return ""
    path = parsed.path or "/"
    if parsed.params:
        path += ";" + parsed.params
    query = parsed.query
    http_scheme = "https" if parsed.scheme == "wss" else "http"
    netloc = _netloc(host, port, http_scheme)
    return urlunparse((parsed.scheme, netloc, path, "", query, ""))


def event_receipt_id(job_id: str, seq: int) -> str:
    return f"{job_id}:e{int(seq)}"


def parse_event_receipt(ident: str) -> tuple[str, int] | None:
    text = str(ident or "")
    if ":e" not in text:
        return None
    job_id, _, rest = text.rpartition(":e")
    if not job_id or not rest.isdigit():
        return None
    return job_id, int(rest)


def envelope_receipts(envelopes: list[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for text in envelopes or []:
        # Only the envelope's own opening tag: its body is remote output or
        # model text, and a tag quoted there must not acknowledge any job.
        chunk = str(text)
        event = EVENT_ID_RE.match(chunk)
        result = None if event else RESULT_ID_RE.match(chunk)
        if event:
            ident = event_receipt_id(event.group(1), int(event.group(2)))
        else:
            ident = result.group(1) if result else ""
        if ident and ident not in seen:
            seen.add(ident)
            out.append(ident)
    return out


class LineBatcher:
    """Split a byte/text stream into 200ms line batches that match the filter."""

    def __init__(self, rec: dict, on_batch):
        self.rec = rec
        self.on_batch = on_batch
        self.buf = ""
        self.overlong = False
        self.nonempty = False
        self.pending: list[str] = []
        self.pattern = rec.get("_pattern")
        self.line_chars = min(MAX_LINE_CHARS, MAX_MATCH_TEXT // max_events(rec.get("max_events")))
        self.closed = False
        self.stamps: list[float] = []
        self.overflow = self.skipped = 0
        self.discarding = False
        self.frozen = False
        self._chunks: list[str] = []
        self._queued = self._missed = 0
        self._ready = asyncio.Event()
        self._timer: asyncio.TimerHandle | None = None
        self.task = asyncio.create_task(self._run())

    def feed(self, text: str) -> None:
        """The connector receive loop cannot wait for matching or queue space."""
        if self.closed or not text:
            return
        if self.discarding:
            end = text.find("\n")
            if end < 0:
                return
            self.discarding = False
            text = text[end + 1:]
        room = MAX_QUEUED_CHARS - self._queued
        if room and text:
            self._chunks.append(text[:room])
            self._queued += len(self._chunks[-1])
        if len(text) > room:
            # Count unchecked lines and discard through the next newline. Never
            # turn the two sides of a gap into a match, even across a restart.
            self.discarding = not text.endswith("\n")
            self._missed += text.count("\n", room) + int(self.discarding)
        self._ready.set()

    async def _run(self) -> None:
        """One scan in flight. Timers, pending batches and callbacks stay on the loop."""
        while True:
            if self._chunks:
                chunks, missed = self._chunks, self._missed
                self._chunks = []
                self._queued = self._missed = 0
            elif self.closed:
                if self.frozen or not self.nonempty:
                    return
                chunks, missed = ["\n"], 0  # EOF completes a partial line
            else:
                self._ready.clear()
                await self._ready.wait()
                continue
            lines, overflow, skipped = await asyncio.to_thread(self._scan, chunks)
            del chunks
            if missed:
                self.buf = ""
                self.overlong = self.nonempty = False
            room = max(0, MAX_BATCH_LINES - len(self.pending))
            self.pending.extend(lines[:room])
            self.overflow += overflow + max(0, len(lines) - room)
            self.skipped += skipped + missed
            self._arm()

    def _scan(self, chunks: list[str]) -> tuple[list[str], int, int]:
        lines = []
        overflow = skipped = 0
        budget_end = time.monotonic() + FEED_MATCH_BUDGET_S
        parts = "".join(chunks).split("\n")
        for i, part in enumerate(parts):
            room = MAX_MATCH_LINE_CHARS - len(self.buf)
            self.buf += part[:room]
            self.overlong |= len(part) > room
            self.nonempty |= bool(part.strip())
            if i < len(parts) - 1:
                if self.nonempty:
                    try:
                        if self.pattern is not None and (self.overlong or time.monotonic() > budget_end):
                            skipped += 1
                        elif (line := self._match(self.buf.rstrip("\r"))) is not None:
                            if len(lines) < MAX_BATCH_LINES:
                                lines.append(line)
                            else:
                                overflow += 1
                    except TimeoutError:
                        skipped += 1
                self.buf = ""
                self.overlong = self.nonempty = False
        return lines, overflow, skipped

    def _match(self, line: str) -> str | None:
        if self.overlong:
            line += "…"
        # Match the whole line (_match_start has its own timeout); only the
        # kept copy is cut, or a match past the cut is never seen.
        start = _match_start(line, self.pattern)
        if start is None:
            return None
        if len(line) > self.line_chars:
            # Show what triggered the watch even deep inside a long log line.
            left = min(max(0, start - self.line_chars // 4), len(line) - self.line_chars)
            right = left + self.line_chars
            line = ("…" if left else "") + line[left:right] + ("…" if right < len(line) else "")
        return " " + line if is_batch_note(line) else line  # literal stdout, not our bookkeeping

    def firehose(self) -> bool:
        now = time.monotonic()
        self.stamps = [t for t in self.stamps if now - t <= FIREHOSE_WINDOW_S]
        return len(self.stamps) >= FIREHOSE_MAX

    def _arm(self) -> None:
        if not self.closed and self._timer is None and (self.pending or self.skipped):
            self._timer = asyncio.get_running_loop().call_later(BATCH_S, self._emit)

    def _emit(self) -> None:
        self._timer = None
        if not self.pending and not self.skipped:
            return
        lines = self.pending
        overflow, skipped = self.overflow, self.skipped
        self.pending, self.overflow, self.skipped = [], 0, 0
        if overflow > 0:
            lines.append(f"… {overflow} more lines in this batch omitted")
        if skipped > 0:
            lines.append(f"… {skipped} lines not checked: line or pattern exceeded processing limits")
        if not overflow and skipped and len(lines) == 1 and self.rec.get("_warned_unchecked"):
            return
        self.stamps.append(time.monotonic())
        try:
            self.on_batch(lines, overflow)
        except Exception:
            logger.exception("monitor batch delivery failed")

    _HELD = {"buf": str, "overlong": bool, "nonempty": bool, "discarding": bool,
             "pending": list, "overflow": int, "skipped": int}

    @classmethod
    def checked(cls, held: dict) -> dict:
        """What freeze() returned, read back from storage."""
        held = {name: held[name] for name, kind in cls._HELD.items() if type(held.get(name)) is kind}
        if "pending" in held:
            held["pending"] = [line for line in held["pending"] if isinstance(line, str)]
        return held

    async def _drain(self) -> None:
        self.closed = True
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._ready.set()
        await asyncio.shield(self.task)

    async def freeze(self) -> dict:
        """Drain without emitting. restore() goes on from what this returns."""
        self.frozen = True
        await self._drain()
        return {name: getattr(self, name) for name in self._HELD}

    def restore(self, held: dict) -> None:
        for name in self._HELD:
            if name in held:
                setattr(self, name, held[name])
        self._arm()

    async def close(self) -> None:
        if not self.frozen:
            await self._drain()
            self._emit()


# A terminal monitor keeps its stderr tail beside the label, never in stdout
# or the execution error. Stored labels are always one line, so the first
# separator is unambiguous even for legacy rows and arbitrary stderr.
_STDERR_SEPARATOR = "\n[fuse-monitor-stderr:v1]\n"


def split_description(value) -> tuple[str, str]:
    label, _, err = str(value or "").partition(_STDERR_SEPARATOR)
    return label, err[-ERR_TAIL_CHARS:]


def stored_description(rec: dict) -> str:
    label = str(rec.get("description") or "")
    if rec.get("kind") == "monitor" and rec.get("err"):
        err = rec["err"][-ERR_TAIL_CHARS:].encode("utf-8", "replace").decode("utf-8")
        return label + _STDERR_SEPARATOR + err
    return label


def stderr_tail(rec: dict) -> str:
    return str(rec.get("err") or "")[-ERR_TAIL_CHARS:] or split_description(rec.get("description"))[1]


def one_line(value) -> str:
    """A header field's text: a blank line in it would end the header early."""
    return " ".join(str(value or "").split())


def _description_line(rec: dict) -> list[str]:
    from .command_jobs import clean_description

    description = clean_description(rec.get("description"))
    return [f"description: {description}"] if description else []


def event_envelope(rec: dict, lines: list[str], seq: int) -> str:
    host = one_line(rec.get("host"))
    source = one_line(rec.get("source") or ("ws" if rec.get("url") else "command"))
    target = one_line(rec.get("url") or rec.get("command"))[:200]
    elapsed = 0
    if rec.get("started"):
        elapsed = int((time.monotonic() - float(rec["started"])) * 1000)
    body = "\n".join(lines) if lines else "(no lines)"
    rows = [
        f'<monitor_event id="{rec["id"]}" seq="{seq}" count="{int(rec.get("event_count") or 0)}">',
        f"host: {host} source: {source} target: {target}",
        *_description_line(rec),
        f"events: {int(rec.get('event_count') or 0)}",
        f"elapsed_ms: {elapsed}",
        "",
        body,
        "</monitor_event>",
    ]
    return "\n".join(rows)


def result_envelope(rec: dict) -> str:
    status = str(rec.get("status") or "")
    source = one_line(rec.get("source") or ("ws" if rec.get("url") else "command"))
    target = one_line(rec.get("url") or rec.get("command"))[:200]
    lines = [
        f'<monitor_result id="{rec["id"]}" state="{status}">',
        f"host: {one_line(rec.get('host'))} source: {source} target: {target}",
        *_description_line(rec),
        f"events: {int(rec.get('event_count') or 0)}",
    ]
    if rec.get("max_events"):
        lines.append(f"max_events: {int(rec['max_events'])}")
        if status == "completed" and int(rec.get("event_count") or 0) >= int(rec["max_events"]):
            lines.append("ended: max_events reached (normal stop)")
    if rec.get("timeout_ms"):
        lines.append(f"timeout_ms: {int(rec['timeout_ms'])}")
    if status == "completed" and rec.get("exit_code") is not None:
        lines.append(f"exit_code: {rec.get('exit_code')}")
    if rec.get("duration_ms") is not None:
        lines.append(f"duration_ms: {rec.get('duration_ms')}")
    if rec.get("error"):
        lines.append(f"error: {one_line(rec['error'])[:200]}")
    err = stderr_tail(rec).strip()
    if err:
        lines.append("stderr: retained (not used as events)")
    out = str(rec.get("out") or "")
    lines.append("")
    lines.append(out[-1500:] if out else "(no output)")
    if err:
        lines.append("")
        lines.append("[stderr]")
        lines.append(err[-800:])
    lines.append("</monitor_result>")
    return "\n".join(lines)
