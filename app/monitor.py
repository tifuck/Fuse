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
# Total matching time one feed() may spend on the event loop. The per-line
# timeout alone let N slow lines stall the loop for N x MATCH_TIMEOUT_S.
FEED_MATCH_BUDGET_S = 0.1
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
                # A set is one piece; ] first in it, or escaped, is a member.
                end = i + 2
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


def match_line(line: str, pattern) -> bool:
    return _match_start(line, pattern) is not None


def _match_start(line: str, pattern) -> int | None:
    text = str(line or "")
    if not text.strip():
        return None
    if pattern is None:
        return 0
    # Model-supplied patterns run on the event loop; a backtracking blowup
    # must not stall every other request.
    try:
        match = pattern.search(text, timeout=MATCH_TIMEOUT_S)
        return match.start() if match else None
    except TimeoutError:
        return None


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
    query = (parsed.query or "")[:800]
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
        self.task: asyncio.Task | None = None
        self.pattern = rec.get("_pattern")
        self.line_chars = min(MAX_LINE_CHARS, MAX_MATCH_TEXT // max_events(rec.get("max_events")))
        self.closed = False
        self.stamps: list[float] = []
        self.overflow = 0
        self.skipped = 0

    def feed(self, text: str) -> None:
        if self.closed or not text:
            return
        budget_end = time.monotonic() + FEED_MATCH_BUDGET_S
        parts = text.split("\n")
        for i, part in enumerate(parts):
            room = MAX_MATCH_LINE_CHARS - len(self.buf)
            self.buf += part[:room]
            self.overlong |= len(part) > room
            self.nonempty |= bool(part.strip())
            if i < len(parts) - 1:
                if self.nonempty:
                    self._add(self.buf.rstrip("\r"), budget_end, overlong=self.overlong)
                self.buf = ""
                self.overlong = self.nonempty = False
        if (self.pending or self.skipped) and self.task is None and not self.closed:
            self.task = asyncio.create_task(self._flush())

    def _add(self, line: str, budget_end: float | None = None, *, overlong: bool = False) -> None:
        if self.pattern is not None and (overlong or (budget_end is not None and time.monotonic() > budget_end)):
            self.skipped += 1
            return
        if overlong:
            line += "…"
        # Match the whole line (match_line has its own timeout); only the
        # kept copy is cut, or a match past the cut is never seen.
        start = _match_start(line, self.pattern)
        if start is not None:
            if len(line) > self.line_chars:
                # Show what triggered the watch even deep inside a long log line.
                left = min(max(0, start - self.line_chars // 4), len(line) - self.line_chars)
                right = left + self.line_chars
                line = ("…" if left else "") + line[left:right] + ("…" if right < len(line) else "")
            if is_batch_note(line):
                line = " " + line  # literal stdout, not our bookkeeping
            # Only the shown lines are kept; the rest is a count, so a
            # firehose cannot grow pending without limit.
            if len(self.pending) < MAX_BATCH_LINES:
                self.pending.append(line)
            else:
                self.overflow += 1

    def firehose(self) -> bool:
        now = time.monotonic()
        self.stamps = [t for t in self.stamps if now - t <= FIREHOSE_WINDOW_S]
        return len(self.stamps) >= FIREHOSE_MAX

    async def _flush(self) -> None:
        try:
            await asyncio.sleep(BATCH_S)
        except asyncio.CancelledError:
            return
        finally:
            self.task = None
        self._emit()

    def _emit(self) -> None:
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

    _HELD = {"buf": str, "overlong": bool, "nonempty": bool, "pending": list, "overflow": int, "skipped": int}

    @classmethod
    def checked(cls, held: dict) -> dict:
        """What freeze() returned, read back from storage."""
        held = {name: held[name] for name, kind in cls._HELD.items() if type(held.get(name)) is kind}
        if "pending" in held:
            held["pending"] = [line for line in held["pending"] if isinstance(line, str)]
        return held

    def freeze(self) -> dict:
        """Stop without emitting. restore() goes on from what this returns."""
        self.closed = True
        if self.task is not None:
            self.task.cancel()
        return {name: getattr(self, name) for name in self._HELD}

    def restore(self, held: dict) -> None:
        for name in self._HELD:
            if name in held:
                setattr(self, name, held[name])
        if self.pending or self.skipped:
            self.task = asyncio.create_task(self._flush())

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        task = self.task
        self.task = None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if self.nonempty:
            self._add(self.buf.rstrip("\r"), overlong=self.overlong)
        self.buf = ""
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


def _description_line(rec: dict) -> list[str]:
    from .command_jobs import clean_description

    description = clean_description(rec.get("description"))
    return [f"description: {description}"] if description else []


def event_envelope(rec: dict, lines: list[str], seq: int) -> str:
    host = rec.get("host") or ""
    source = rec.get("source") or ("ws" if rec.get("url") else "command")
    target = (rec.get("url") or rec.get("command") or "")[:200]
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
    source = rec.get("source") or ("ws" if rec.get("url") else "command")
    target = (rec.get("url") or rec.get("command") or "")[:200]
    lines = [
        f'<monitor_result id="{rec["id"]}" state="{status}">',
        f"host: {rec.get('host') or ''} source: {source} target: {target}",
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
        lines.append(f"error: {str(rec['error'])[:200]}")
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
