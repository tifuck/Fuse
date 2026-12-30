"""Hourly counts of dashboard tool calls: how each tool fared, and how the
model used run_code.

tool_failures keeps the detail of each failed call; this keeps the counts
behind them: one row per UTC hour, tool, phase, mode, agent, os, source,
model, status, kind and signature, with call counts, summed and longest
latency, argument and output size, and repeats (calls that hit a failure
their run had already hit with the same command, path, URL or pattern: the
model did not learn from the error; before 2026-12-12 any call with the same
signature counted). No user, thread, arguments or output are stored.

mode: chat, coding or code_only (file and shell tools only inside run_code).
agent: main, sub (a subagent), or auto (scheduled or unattended).
os: the host a host tool ran on (linux, windows, macos, ...); '' for others.
source: the model's source type (claude, openrouter, ...). A signature is
an error's first line with quoted text, paths, URLs, addresses, numbers, ids
and a failed helper call's subject replaced (words of the message itself
remain, such as an undefined name), or a failed command's program name.

phase: '' a direct call; 'code' a call a run_code snippet made; 'code_bg' one
it made after it moved to the background; 'job' how a background command or
monitor ended.
status: ok; moved (went on in the background: how it ends is its own row, in
phase code_bg or job); error (the tool failed: kind is its tool_failures bucket); exit (a
command ran and exited non-zero, a search's no-match aside: kind is the exit
code's bucket, sig the program); interrupted; not_run (held back by the step
gate or a snippet's own ordering); refused (run_code refused a helper call
before it became one: kind says why); note (something about calls, not a call:
kind names it, such as run_code's promise_text or a tip the harness gave).

Counts are kept in memory and written as one sorted upsert batch at most every
FLUSH_S seconds, off the event loop; summary() and shutdown flush the rest.
Counting never raises into a chat stream. Memory is bounded: a tool keeps at most
MAX_SIGS_PER_HOUR_TOOL signatures an hour (the rest count as "<other>") and at
most MAX_PENDING_KEYS rows wait for the database (new ones are dropped).

Latency is kept as four buckets (under 100 ms, 1 s, 10 s, and over) for calls that
ran. Rows older than TOOL_STATS_HOURLY_DAYS (whole UTC days) are summed into
tool_call_stats_daily, without signatures, and deleted from tool_call_stats;
daily rows are pruned after TOOL_STATS_DAILY_DAYS. TOOL_TELEMETRY_ENABLED=false
stops counting. telemetry_analytics() reads both tables for the admin page and
the agent.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from . import db
from .config import settings
from .tool_failures import classify

logger = logging.getLogger(__name__)

FLUSH_S = 10
PRUNE_S = 6 * 3600
MAX_SIGS_PER_HOUR_TOOL = 100
MAX_PENDING_KEYS = 10_000
# Tools whose signatures are tracked at once: names come from the model.
MAX_SIG_TOOLS = 1000
DAILY = "tool_call_stats_daily"
ISSUES = 50
TABLE = "tool_call_stats"
# Runs whose failures are remembered, to count repeats.
RUNS = 2048

_lock = threading.Lock()
# (hour, tool, phase, mode, agent, os, source, model, status, kind, sig)
#   -> [calls, total_ms, max_ms, in_chars, out_chars, truncated, repeats, ms_lt100, ms_lt1s, ms_lt10s, ms_ge10s]
_pending: dict[tuple, list[int]] = {}
# (hour, tool) -> the signatures seen this hour; cleared when the hour rolls.
_sigs: dict[tuple, set] = {}
# run -> the (tool, status, kind, sig) failures it has hit, newest run last.
_seen: OrderedDict[str, set] = OrderedDict()
_flushed = time.monotonic()
_pruned = -PRUNE_S
_task: asyncio.Future | None = None

_SCRUB = (
    # A property read keeps the property: "(reading 'split')" says what the code took for granted.
    (re.compile(r"\(reading '([A-Za-z_$][\w$]{0,30})'\)"), r"(reading \1)"),
    (re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.I), "<url>"),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w.-]+)?"), "<email>"),
    (re.compile(r"'[^']*'|\"[^\"]*\"|`[^`]*`"), "<s>"),
    (re.compile(r"(?:[A-Za-z]:)?[\w.~-]*[/\\][^\s,;:)\]]*"), "<path>"),
    # Host names, and the word after the few phrases that name a person, host or account.
    (re.compile(r"\b(?:[a-z0-9-]+\.)+(?:com|net|org|io|dev|ai|co|app|cloud|internal|local|lan|home|corp|gov|edu|me|xyz"
                r"|info|biz|us|uk|de|ca|eu|tech|site|online)\b", re.I), "<host>"),
    (re.compile(r"\b(for user|hostname|host:|account|login as|role)\s+(?!<)[^\s:,;)]+", re.I), r"\1 <name>"),
    # Tokens: 16+ characters with letters and digits, or 20+ letters in mixed case.
    (re.compile(r"(?<![\w<-])(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{16,}(?![\w-])"), "<token>"),
    (re.compile(r"\b(?=[a-z]*[A-Z][a-z]*[A-Z][a-z]*[A-Z][a-z]*[A-Z])[A-Za-z]{20,}\b"), "<token>"),
    (re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b", re.I), "<id>"),
    (re.compile(r"\b\d+(?:\.\d+)*\b"), "<n>"),
    (re.compile(r"\S{41,}"), "<long>"),
)
_helper_call: re.Pattern | None = None
SIGNATURE_SCAN = 400
# Commands around the one that failed: cd, set, a pipe's tail (PowerShell's too). The program is the last other one.
_PLUMBING = frozenset({"cd", "set", "export", "source", ".", "echo", "true", "sleep", "tail", "head", "tee", "cat", "exit", "return",
                       "out-string", "out-null", "out-host", "select-object", "sort-object", "where-object",
                       "foreach-object", "format-table", "format-list", "measure-object", "write-output", "write-host",
                       "tee-object"})
# "&" is PowerShell's call operator: & "C:\\…\\py.exe" runs py.
_WRAPPERS = ("sudo", "env", "time", "nohup", "exec", "command", "&")
# A shell started with a whole script to run (cmd /c "..."): the program is in the script.
_RUNNER = re.compile(r"^\s*(?:&\s*)?[\"']?(?:[^\s\"']*[/\\])?(?:cmd|powershell|pwsh|bash|sh)(?:\.exe)?[\"']?\s+"
                     r"(?:/c|/k|-c|-command)\s+([\"'])([\s\S]*)\1\s*$", re.I)
_RUNNERS = ("cmd", "powershell", "pwsh", "bash", "sh")
_RUN_FLAGS = ("/c", "/k", "-c", "-command")
# Exit 1 of a process lookup is "none found", not a failure (2026-11-30..12-12: 164 pgrep exits counted).
_NONE_FOUND = frozenset({"pgrep", "pidof"})
# Shell words before a command (if, do, ...), or a whole part that only closes or opens a block (done, fi, for x in y).
_KEYWORDS = ("if", "then", "else", "elif", "do", "while", "until", "!", "{", "}", "try", "catch", "finally")
_CLOSERS = frozenset({"fi", "done", "esac", "}", "then", "do", "else"})
_HEADERS = ("for", "case", "select", "function")
# A heredoc's body is input, not commands: "python3 - <<'PY' ... PY" ran python3, not PY.
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?\n\s*\2[ \t]*(?=\n|$)", re.S)
_RAN = ("ok", "error", "exit")
# Outcomes that are no issue: it worked, the user stopped it, or it goes on in the background.
_FINE = ("ok", "interrupted", "moved")


def _hour(hours_ago: int = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).strftime("%Y-%m-%dT%H:00:00Z")


def signature(text) -> str:
    """An error's first line with what may be the user's replaced: quoted text, paths, URLs, addresses, numbers,
    ids, and the subject of a failed helper call ("read_file a/b.py: ..." is "read_file: ...")."""
    global _helper_call
    if _helper_call is None:
        from .code_worker import HELPERS

        _helper_call = re.compile(r"^(?:Error: )?(" + "|".join(map(re.escape, HELPERS)) + r") [^:\n]*: ")
    line = next((part.strip() for part in str(text or "").splitlines() if part.strip()), "")
    # Only its start is kept (128 characters): the scrub patterns cost the square of a long line.
    line = _helper_call.sub(r"\1: ", line, count=1)[:SIGNATURE_SCAN]
    for pattern, replacement in _SCRUB:
        line = pattern.sub(replacement, line)
    return " ".join(line.split())[:128]


def program(command) -> str:
    """The program a failed command most likely failed in: the last of its commands that is not plumbing (cd,
    set, a pipe's tail), without variables, wrappers (sudo, env) or path; "<cmd>" when that is no plain name."""
    if runner := _RUNNER.match(str(command or "")):
        return program(runner.group(2))
    names = []
    text = _HEREDOC.sub(lambda m: f"<<{m.group(2)}{m.group(3)}", str(command or ""))
    # A quoted span (including multiline inline scripts like `node -e "a; return x"`) is one token,
    # never split on ; | & or newlines inside it; a quoted program path keeps its basename.
    text = re.sub(r"([\"'])([\s\S]*?)\1", lambda m: re.sub(r"[ \t\r\n;|&]+", "_", m.group(2)), text)
    for part in re.split(r"&&|\|\||[;|\n]", text):
        words = [word for word in part.split() if not re.match(r"^\w+=", word)]
        if len(words) > 2 and words[0].startswith("$") and words[1] == "=":
            # PowerShell: $out = git push
            words = words[2:]
        while words and (words[0] in _WRAPPERS or words[0] in _KEYWORDS):
            if words.pop(0) in _WRAPPERS[:-1]:
                # sudo -n make, command -v node: the wrapper's options are not the program.
                while words and words[0].startswith("-"):
                    if words.pop(0) in ("-u", "-g") and words:
                        words.pop(0)
        if len(words) > 2 and words[0].lower().removesuffix(".exe") in _RUNNERS and words[1].lower() in _RUN_FLAGS:
            words = words[2:]
        if not words or words[0] in _HEADERS or (len(words) == 1 and words[0].rstrip(")") in _CLOSERS):
            continue
        if name := re.sub(r"\.exe$", "", re.split(r"[/\\]", words[0].lstrip("({"))[-1], flags=re.I):
            names.append(name)
    plain = [n for n in names if re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,31}", n)]
    return next((n for n in reversed(plain) if n.lower() not in _PLUMBING), plain[-1] if plain else "<cmd>")


def exit_bucket(code: int, os: str = "") -> str:
    """1, 2 (misuse), 124 (timeout's), 126 (not executable), 127 (not found), signal (129-255 on a POSIX host),
    win (below 0 or over 255: a Windows status such as 0xC0000005, never a POSIX exit) or other."""
    if code in (1, 2, 124, 126, 127):
        return str(code)
    if code < 0 or code > 255:
        return "win"
    return "signal" if code > 128 and os != "windows" else "other"


def _no_match(command, code, output: str = "") -> bool:
    from .code_mode import no_match

    return no_match(command, code, output) or (code == 1 and program(command) in _NONE_FOUND)


def context(diag: dict | None, session: dict | None, *, coding: bool = False) -> dict:
    """The run-level dimensions of a call's counts: model, source, run (for repeats; never stored), mode, agent."""
    diag, session = diag or {}, session or {}
    requester = session.get("requester") if isinstance(session.get("requester"), dict) else {}
    return {
        "model": str(diag.get("model") or ""),
        "source": str(diag.get("source_type") or ""),
        "run": str(diag.get("run_id") or session.get("run_id") or ""),
        "mode": "code_only" if session.get("code_only") else "coding" if session.get("coding") or coding else "chat",
        "agent": ("sub" if requester.get("role") == "subagent"
                  else "auto" if session.get("unattended") else "main"),
    }


def os_name(agent_os) -> str:
    """A host's agent_os as one word: windows, macos, linux, ... ('' unknown)."""
    low = str(agent_os or "").strip().lower()
    return "windows" if low.startswith("win") else "macos" if low.startswith(("darwin", "mac")) else low[:16]


def count(name: str, status: str, *, kind: str = "", sig: str = "", phase: str = "", model: str = "", mode: str = "",
          agent: str = "", os: str = "", source: str = "", run: str = "", ms=0, in_chars=0, out_chars=0,
          truncated: bool = False, n: int = 1, subject: str = "") -> None:
    """Add n calls (or notes) to one row. Never raises; never waits on the database. subject: what the call
    touched (a command, path, URL or pattern; never stored), so a repeat is the same failure on the same thing."""
    global _flushed, _task
    if not settings.tool_telemetry_enabled:
        return
    try:
        tool = re.sub(r"[^\w.$:-]", "", str(name or ""))[:64] or "unknown"
        status, kind, sig = str(status)[:16], str(kind or "")[:32], str(sig or "")[:128]
        hour = _hour()
        dims = (tool, str(phase)[:16], str(mode)[:16], str(agent)[:16], str(os)[:16], str(source)[:32],
                str(model or "")[:255], status, kind)
        ms, in_chars, out_chars = (max(0, int(v or 0)) for v in (ms, in_chars, out_chars))
        bucket = 7 if ms < 100 else 8 if ms < 1000 else 9 if ms < 10_000 else 10
        with _lock:
            repeats = 0
            if run and status in ("error", "exit", "refused"):
                # The same failure again in one run: the model did not act on what the first one told it.
                seen = _seen.setdefault(run, set())
                _seen.move_to_end(run)
                key = (tool, status, kind, sig, hash(subject) if subject else 0)
                repeats = n if key in seen else n - 1
                seen.add(key)
                while len(_seen) > RUNS:
                    _seen.popitem(last=False)
            if sig and sig != "<other>":
                if _sigs and next(iter(_sigs))[0] != hour:
                    _sigs.clear()
                seen = _sigs.get((hour, tool))
                if seen is None and len(_sigs) < MAX_SIG_TOOLS:
                    seen = _sigs[(hour, tool)] = set()
                if seen is None or (sig not in seen and len(seen) >= MAX_SIGS_PER_HOUR_TOOL):
                    sig = "<other>"
                else:
                    seen.add(sig)
            key = (hour, *dims, sig)
            if key not in _pending and len(_pending) >= MAX_PENDING_KEYS:
                key = (hour, *dims, "<other>")
            # Past the cap (a database outage) a new row is dropped, not kept.
            if key in _pending or len(_pending) < MAX_PENDING_KEYS:
                row = _pending.setdefault(key, [0] * 11)
                row[0] += n
                row[1] += ms
                row[2] = max(row[2], ms)
                row[3] += in_chars
                row[4] += out_chars
                row[5] += 1 if truncated else 0
                row[6] += repeats
                if status in _RAN:
                    row[bucket] += n
        if time.monotonic() - _flushed >= FLUSH_S and (_task is None or _task.done()):
            _flushed = time.monotonic()
            _task = asyncio.get_running_loop().create_task(asyncio.to_thread(flush))
    except Exception:
        logger.debug("tool stats skipped", exc_info=True)


def probe_miss(trace: dict) -> bool:
    """A file().exists() read that answered false, not a permission or host failure."""
    return (trace.get("status") == "error" and trace.get("kind") in (None, "", "tool_error", "not_found")
            and bool(re.search(r"no such file|not found|does not exist|cannot find",
                               str(trace.get("error") or trace.get("output") or ""), re.I)))


_JS_ERRORS = {"SyntaxError": "syntax_error", "ReferenceError": "reference_error", "TypeError": "type_error"}


def record(name: str, trace: dict | None, *, phase: str = "", latency_ms: int | None = None, in_chars: int = 0,
           truncated: bool | None = None, probe: bool = False, **ctx) -> None:
    """Count one settled call from its trace. ctx: count's model, mode, agent, os, source and run."""
    try:
        trace = trace or {}
        status, kind, code, sig = str(trace.get("status") or ""), str(trace.get("kind") or ""), trace.get("exit_code"), ""
        if kind == "not_run":
            status, kind = "not_run", ""
        elif status == "running" or trace.get("execution_status") == "running":
            status, kind = "moved", ""
        elif status == "interrupted":
            kind = classify(str(trace.get("error") or ""), kind=kind)
        elif probe and name == "read_file" and probe_miss(trace):
            status, kind = "ok", ""
            note(name, "exists_missing", phase=phase, **ctx)
        elif status == "error":
            error = str(trace.get("error") or "")
            # run_code sets sig (and stats_kind) where its error text quotes a command or a failed call's subject.
            stats_kind = trace.get("stats_kind")
            if name == "run_code" and not stats_kind and kind in ("", "tool_error", "code_error"):
                message = error.removeprefix("Error: ")
                if message.startswith(("Stopped: the run_code call that made it has ended",
                                       "Stopped: this run_code call has ended")):
                    stats_kind = "run_ended"
                elif category := _JS_ERRORS.get(message.partition(":")[0]):
                    # Keep code_error as the issue kind; count JS subtypes even after signatures roll off.
                    stats_kind = "code_error"
                    note(name, category, phase=phase, **ctx)
            kind = str(stats_kind or classify(error, kind=kind))
            sig = str(trace.get("sig") or "") or ("" if kind == "command_failed" else signature(error))
        elif (name == "run_terminal_command" and type(code) is int and code != 0
              and not _no_match(trace.get("command"), code, str(trace.get("output") or ""))):
            status, kind, sig = "exit", exit_bucket(code, ctx.get("os", "")), program(trace.get("command"))
        else:
            status, kind = "ok", ""
        subject = next((str(trace[k]) for k in ("command", "path", "url", "pattern", "query") if trace.get(k)), "")
        count(name, status, kind=kind, sig=sig, phase=phase, ms=latency_ms, in_chars=in_chars,
              out_chars=trace.get("output_chars"), subject=subject,
              truncated=bool(trace.get("truncated")) if truncated is None else bool(truncated), **ctx)
        if trace.get("read_fallback"):
            # A read a line read refused, answered from the file's bytes (app/workspace.py _bytes_text).
            note(name, "read_fallback", phase=phase, **ctx)
    except Exception:
        logger.debug("tool stats skipped", exc_info=True)


def note(name: str, kind: str, *, phase: str = "", n: int = 1, **ctx) -> None:
    """Count something about calls that is not a call (status note)."""
    ctx.pop("run", None)
    count(name, "note", kind=kind, phase=phase, n=n, **ctx)


def snippet_outcome(calls: int, status: str, reuse: bool, **ctx) -> None:
    """Pair bounded usage buckets with the final outcome, never the handoff to a job."""
    if status not in ("done", "error"):
        return
    result = "ok" if status == "done" else "error"
    batch = "0" if not calls else "1" if calls == 1 else "2_4" if calls <= 4 else "5p"
    note("run_code", f"calls_{batch}_{result}", **ctx)
    note("run_code", f"{'reuse' if reuse else 'no_reuse'}_{result}", **ctx)


def job(rec: dict) -> None:
    """Count how a background command or monitor ended (phase 'job'; a command_jobs record)."""
    try:
        name = "monitor" if rec.get("kind") == "monitor" else "run_terminal_command"
        state, code, kind, sig = str(rec.get("status") or ""), rec.get("exit_code"), "", ""
        if state == "completed" and type(code) is int and code != 0 and not _no_match(rec.get("command"), code, str(rec.get("out") or "")):
            status, kind, sig = "exit", exit_bucket(code), program(rec.get("command"))
        elif state == "completed":
            status = "ok"
        elif state == "cancelled" and rec.get("user_cancelled"):
            status, kind = "interrupted", "user"
        elif state == "cancelled" and rec.get("_firehose"):
            # A watch stopped for matching too often: its filter was too wide.
            status, kind = "error", "firehose"
        else:
            status, kind = ("interrupted" if state == "cancelled" else "error"), state
        count(name, status, kind=kind, sig=sig, phase="job", ms=rec.get("duration_ms"),
              out_chars=rec.get("out_chars") or rec.get("out_bytes"), truncated=bool(rec.get("output_incomplete")))
    except Exception:
        logger.debug("tool stats skipped", exc_info=True)


def subagent(run_row: dict, status: str, *, duration_ms: int = 0, error: str = "") -> None:
    """Count how a subagent run ended (tool spawn_subagent, phase 'agent', agent 'sub'; a chat_runs row)."""
    try:
        request = run_row.get("request") if isinstance(run_row, dict) else None
        request = request if isinstance(request, dict) else {}
        agent = request.get("agent") if isinstance(request.get("agent"), dict) else {}
        mode = "code_only" if agent.get("code_only") else "coding" if agent.get("coding") else "chat"
        kind, sig = "", ""
        if status == "completed":
            outcome = "ok"
        elif status == "failed":
            outcome, kind, sig = "error", "failed", signature(error)
        else:
            outcome, kind = "interrupted", str(status)
        count("spawn_subagent", outcome, kind=kind, sig=sig, phase="agent", agent="sub", mode=mode,
              model=str(request.get("model") or ""), source=str(request.get("source_type") or ""), ms=duration_ms)
    except Exception:
        logger.debug("tool stats skipped", exc_info=True)


def flush() -> None:
    """Write every pending count in one transaction. Never raises."""
    global _pruned
    with _lock:
        # Sorted by key: two flushes at once take their row locks in one order.
        batch = sorted((*key, *vals) for key, vals in _pending.items())
        _pending.clear()
    if not batch:
        return
    try:
        with db.tx() as conn:
            conn.executemany(
                f"""INSERT INTO {TABLE} (hour, tool, phase, mode, agent, os, source, model, status, kind, sig,
                     calls, total_ms, max_ms, in_chars, out_chars, truncated, repeats,
                     ms_lt100, ms_lt1s, ms_lt10s, ms_ge10s)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(hour, tool, phase, mode, agent, os, source, model, status, kind, sig) DO UPDATE SET
                     calls=calls+excluded.calls, total_ms=total_ms+excluded.total_ms,
                     max_ms=MAX(max_ms, excluded.max_ms), in_chars=in_chars+excluded.in_chars,
                     out_chars=out_chars+excluded.out_chars, truncated=truncated+excluded.truncated,
                     repeats=repeats+excluded.repeats, ms_lt100=ms_lt100+excluded.ms_lt100,
                     ms_lt1s=ms_lt1s+excluded.ms_lt1s, ms_lt10s=ms_lt10s+excluded.ms_lt10s,
                     ms_ge10s=ms_ge10s+excluded.ms_ge10s""",
                batch,
            )
    except Exception:
        # shortcut: a failed batch is dropped, not retried (counts, not records); requeue it if outages must not lose any.
        logger.warning("tool stats: dropped a batch of %d rows", len(batch), exc_info=True)
    if time.monotonic() - _pruned >= PRUNE_S:
        _pruned = time.monotonic()
        try:
            rollup_and_prune(_flush=False)
        except Exception:
            logger.warning("tool stats: rollup failed", exc_info=True)


_DIMS = "tool, phase, mode, agent, os, source, model, status, kind"
_SUMS = "calls, total_ms, max_ms, in_chars, out_chars, truncated, repeats, ms_lt100, ms_lt1s, ms_lt10s, ms_ge10s"


def _has_table(name: str) -> bool:
    with db.tx() as conn:
        return bool(conn.native("SELECT 1 FROM information_schema.tables WHERE table_schema=DATABASE()"
                                " AND table_name=%s", (name,)).fetchone())


def rollup_and_prune(*, now: datetime | None = None, _flush: bool = True) -> dict:
    """Sum hourly rows older than TOOL_STATS_HOURLY_DAYS (whole UTC days) into daily rows and delete them, then delete
    daily rows older than TOOL_STATS_DAILY_DAYS. One short transaction per day, so a day is in one table or the other,
    never both. Without the daily table (migration not applied) hourly rows just age out at the daily limit."""
    if _flush:
        flush()
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    hourly_days = max(1, int(settings.tool_stats_hourly_days or 30))
    daily_days = max(hourly_days, int(settings.tool_stats_daily_days or 365))
    cutoff_hour = (now - timedelta(days=hourly_days)).strftime("%Y-%m-%d") + "T00:00:00Z"
    daily_cutoff = (now - timedelta(days=daily_days)).strftime("%Y-%m-%d")
    out = {"rolled_rows": 0, "deleted_hourly": 0, "deleted_daily": 0}
    if not _has_table(DAILY):
        out["deleted_hourly"] = int(db.execute(f"DELETE FROM {TABLE} WHERE hour < ?",
                                               (daily_cutoff + "T00:00:00Z",)).rowcount or 0)
        return out
    days = [str(r["day"]) for r in db.fetchall(
        f"SELECT DISTINCT SUBSTR(hour, 1, 10) AS day FROM {TABLE} WHERE hour < ? ORDER BY day", (cutoff_hour,))]
    for day in days:
        start = day + "T00:00:00Z"
        end = (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%dT00:00:00Z")
        with db.tx() as conn:
            rows = conn.execute(
                f"""SELECT {_DIMS}, SUM(calls), SUM(total_ms), MAX(max_ms), SUM(in_chars), SUM(out_chars), SUM(truncated),
                           SUM(repeats), SUM(ms_lt100), SUM(ms_lt1s), SUM(ms_lt10s), SUM(ms_ge10s)
                    FROM {TABLE} WHERE hour >= ? AND hour < ? GROUP BY {_DIMS}""" + db.for_update(conn),
                (start, end)).fetchall()
            if rows:
                conn.executemany(
                    f"""INSERT INTO {DAILY} (day, {_DIMS}, {_SUMS}) VALUES ({','.join('?' * 21)})
                       ON CONFLICT(day, {_DIMS}) DO UPDATE SET
                         calls=calls+excluded.calls, total_ms=total_ms+excluded.total_ms,
                         max_ms=MAX(max_ms, excluded.max_ms), in_chars=in_chars+excluded.in_chars,
                         out_chars=out_chars+excluded.out_chars, truncated=truncated+excluded.truncated,
                         repeats=repeats+excluded.repeats, ms_lt100=ms_lt100+excluded.ms_lt100,
                         ms_lt1s=ms_lt1s+excluded.ms_lt1s, ms_lt10s=ms_lt10s+excluded.ms_lt10s,
                         ms_ge10s=ms_ge10s+excluded.ms_ge10s""",
                    [(day, *r.values()) for r in rows])
            cur = conn.execute(f"DELETE FROM {TABLE} WHERE hour >= ? AND hour < ?", (start, end))
        out["rolled_rows"] += len(rows)
        out["deleted_hourly"] += int(cur.rowcount or 0)
    out["deleted_daily"] = int(db.execute(f"DELETE FROM {DAILY} WHERE day < ?", (daily_cutoff,)).rowcount or 0)
    return out


def _est_percentile(buckets: tuple, max_ms: int, q: float) -> int | None:
    """The q quantile (0..1) of latencies kept as counts under 100, 1000 and 10000 ms and above, by linear
    interpolation inside the bucket it falls in; the last bucket ends at the longest call. None without calls."""
    total = sum(buckets)
    if not total:
        return None
    lows, highs = (0, 100, 1000, 10_000), (100, 1000, 10_000, max(10_000, max_ms))
    target, seen = q * total, 0
    for n, low, high in zip(buckets, lows, highs):
        if n and seen + n >= target:
            return min(max_ms, int(low + (target - seen) / n * (high - low)))
        seen += n
    return max_ms


def family(model: str) -> str:
    """A model without its route: openrouter/anthropic/claude-opus-5.5 and claude/claude-opus-5-5 are claude-opus-5-5."""
    return str(model or "unknown").rsplit("/", 1)[-1].lower().replace(".", "-") or "unknown"


def _add(group: dict, key: str, status: str, row) -> None:
    g = group.setdefault(key, {"calls": 0, "ok": 0, "error": 0, "exit": 0, "interrupted": 0, "not_run": 0,
                               "refused": 0, "moved": 0, "repeats": 0, "total_ms": 0, "max_ms": 0})
    n = int(row["calls"] or 0)
    g["calls"] += n
    g[status] = g.get(status, 0) + n
    g["repeats"] += int(row["repeats"] or 0)
    if status in _RAN:
        g["total_ms"] += int(row["total_ms"] or 0)
        g["max_ms"] = max(g["max_ms"], int(row["max_ms"] or 0))


def _rates(group: dict) -> dict:
    for g in group.values():
        ran = g["ok"] + g["error"] + g["exit"]
        g["failure_rate"] = round(g["error"] / ran, 4) if ran else None
        g["exit_rate"] = round(g["exit"] / ran, 4) if ran else None
        g["avg_ms"] = round(g.pop("total_ms") / ran) if ran else None
    return dict(sorted(group.items(), key=lambda item: -item[1]["calls"]))


# Who most likely has to act on an outcome, by its kind (or status): a heuristic to sort issues by, not a verdict.
# fuse: Fuse's code or server; model: the model's call (a prompt, tool description or schema can steer it);
# command: a command that ran and failed (a wrong command, or what it checked failed); environment: a host, site or
# provider; limit: a Fuse-side limit; user: the user's decision; policy: the permission judge (Jev) refused it;
# cascade: held back by, or thrown from, an earlier failure counted on its own row.
_CAUSES = {
    "fuse": ("internal_exception", "worker", "busy", "unavailable", "run_ended"),
    "model": ("malformed_call", "unknown_tool", "tool_not_loaded", "invalid_arguments", "no_valid_query", "over_call_cap",
              "not_allowed", "not_found", "unknown_skill", "refused", "code_error", "timeout", "memory", "cpu", "firehose",
              "unknown_helper", "bad_args", "args_not_object", "args_too_big", "not_in_background", *_JS_ERRORS.values(),
              "over_result_budget", "not_in_mode", "truncated_call", "too_large", "not_text"),
    "command": ("command_failed", "command_moved", "timed_out"),
    "environment": ("upstream_error", "vault_locked", "lost", "failed", "outdated_connector", "unsafe_temp", "interrupted"),
    "limit": ("budget_exhausted", "rate_limited"),
    "user": ("permission_denied",),
    "policy": ("judge_denied",),
    "cascade": ("call_failed",),
}
_CAUSE = {kind: cause for cause, kinds in _CAUSES.items() for kind in kinds}


def _cause(status: str, kind: str) -> str:
    if status == "not_run":
        return "cascade"
    if status == "exit":
        return "command"
    return _CAUSE.get(kind, "unknown")


def summary(*, hours: int = 168) -> dict:
    """The last hours of counts, shaped to find where a problem lives.

    by_tool, by_model, by_family (the model without its route), by_mode, by_agent, by_os, by_source, by_phase and
    by_tool_model (tool, then model) hold the calls: failure_rate is error and exit_rate exit, each over the calls
    that ran (ok + error + exit); repeats are failures their run had already hit. jobs: how background commands,
    monitors and subagents ended. issues: the commonest non-ok outcomes, each with its signature, first and last hour,
    likely_cause (who most likely has to act, by its kind: _CAUSES), repeats, its split by mode and os, per model
    its count, that model's calls of the tool (of) and the rate, and spread: all_models (every model that used the
    tool hit it: look at Fuse, the tool or the shared prompt), some_models (look at those models and how they are
    prompted) or one_model_used_it (nothing to compare yet). notes: what run_code and the harness's tips counted,
    per model. deploys: when each release started running in the window, to tell before a fix from after it."""
    flush()
    hours = max(1, min(int(hours), 24 * 365))
    start = datetime.now(timezone.utc) - timedelta(hours=hours)
    since = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    sums = "SUM(calls) AS calls, SUM(total_ms) AS total_ms, MAX(max_ms) AS max_ms, SUM(repeats) AS repeats"
    sql = (f"SELECT {_DIMS}, sig, {sums}, MIN(hour) AS first_hour, MAX(hour) AS last_hour"
           f" FROM {TABLE} WHERE hour >= ? GROUP BY {_DIMS}, sig")
    args = (since,)
    if hours > 24 and _has_table(DAILY):
        # Include only buckets starting inside the window, in one snapshot across rollups.
        # Daily counts have no signature or finer timestamp than the start of the day.
        sql += (f" UNION ALL SELECT {_DIMS}, '' AS sig, {sums},"
                " CONCAT(MIN(day), 'T00:00:00Z'), CONCAT(MAX(day), 'T00:00:00Z')"
                f" FROM {DAILY} WHERE day >= ? GROUP BY {_DIMS}")
        first_day = start.date() if since.endswith("T00:00:00Z") else start.date() + timedelta(days=1)
        args += (first_day.isoformat(),)
    rows = db.fetchall(sql, args)
    groups = ("by_tool", "by_model", "by_family", "by_mode", "by_agent", "by_os", "by_source", "by_phase")
    out: dict = {"hours": hours, "calls": 0, **{g: {} for g in groups}, "by_tool_model": {}, "by_kind": {}, "jobs": {},
                 "issues": [], "notes": {}, "deploys": []}
    issues: dict[tuple, dict] = {}
    # (tool, lifecycle outcome or call) -> {model: its calls of that tool}.
    used: dict[tuple, dict] = {}
    for r in rows:
        n, status, tool, kind, sig = int(r["calls"] or 0), str(r["status"]), str(r["tool"]), str(r["kind"]), str(r["sig"])
        model, phase = str(r["model"] or "unknown"), str(r["phase"] or "direct")
        mode, osn = str(r["mode"] or "unknown"), str(r["os"] or "none")
        if status == "note":
            item = out["notes"].setdefault(f"{tool}.{kind}", {"n": 0, "by_model": {}})
            item["n"] += n
            item["by_model"][model] = item["by_model"].get(model, 0) + n
            continue
        tally = used.setdefault((tool, phase in ("job", "agent")), {})
        tally[model] = tally.get(model, 0) + n
        if phase in ("job", "agent"):
            _add(out["jobs"], tool, status, r)
        else:
            out["calls"] += n
            keys = (tool, model, family(model), mode, str(r["agent"] or "unknown"), osn, str(r["source"] or "unknown"),
                    phase)
            for group, key in zip(groups, keys):
                _add(out[group], key, status, r)
            _add(out["by_tool_model"].setdefault(tool, {}), model, status, r)
            if status == "error":
                out["by_kind"][kind] = out["by_kind"].get(kind, 0) + n
        if status not in _FINE:
            issue = issues.setdefault((tool, phase, status, kind, sig), {
                "tool": tool, "phase": phase, "status": status, "kind": kind, "sig": sig,
                "likely_cause": _cause(status, kind), "n": 0, "repeats": 0, "first_hour": str(r["first_hour"]),
                "last_hour": str(r["last_hour"]), "modes": {}, "os": {}, "models": {}})
            issue["n"] += n
            issue["repeats"] += int(r["repeats"] or 0)
            issue["first_hour"] = min(issue["first_hour"], str(r["first_hour"]))
            issue["last_hour"] = max(issue["last_hour"], str(r["last_hour"]))
            issue["modes"][mode] = issue["modes"].get(mode, 0) + n
            issue["os"][osn] = issue["os"].get(osn, 0) + n
            issue["models"][model] = issue["models"].get(model, 0) + n
    for group in (*groups, "jobs"):
        out[group] = _rates(out[group])
    out["by_tool_model"] = {tool: _rates(models) for tool, models in out["by_tool_model"].items()}
    for issue in issues.values():
        tally = used.get((issue["tool"], issue["phase"] in ("job", "agent")), {})
        hit = issue["models"]
        issue["models"] = {model: {"n": k, "of": tally.get(model, k), "rate": round(k / (tally.get(model) or k), 4)}
                           for model, k in sorted(hit.items(), key=lambda item: -item[1])}
        issue["spread"] = ("one_model_used_it" if len(tally) < 2
                           else "all_models" if set(hit) >= set(tally) else "some_models")
    out["by_kind"] = dict(sorted(out["by_kind"].items(), key=lambda item: -item[1]))
    out["issues"] = sorted(issues.values(), key=lambda item: -item["n"])[:ISSUES]
    out["notes"] = dict(sorted(out["notes"].items(), key=lambda item: -item[1]["n"]))
    out["deploys"] = [{"sha": str(r["key"]).removeprefix("deployed:")[:12], "at": str(r["value"])} for r in db.fetchall(
        "SELECT key, value FROM schema_meta WHERE key LIKE 'deployed:%' AND value >= ? ORDER BY value", (since,))]
    return out


RANGES = {"6h": (6, "hour"), "24h": (24, "hour"), "7d": (168, "hour"), "30d": (720, "day"), "90d": (2160, "day"),
          "1y": (8760, "day")}
PHASES = ("direct", "code", "code_bg", "job", "agent")
_STATUSES = ("ok", "error", "exit", "refused", "not_run", "interrupted", "moved")
_PAYLOAD_KEYS = ("in_chars", "out_chars", "truncated", "avg_in_chars", "avg_out_chars", "truncation_rate")
_ROW_KEYS = ("calls", "ran", *_STATUSES, "repeats", "failure_rate", "exit_rate", "repeat_rate", "avg_ms", "p50_ms", "p95_ms",
             "max_ms", *_PAYLOAD_KEYS)
_SUM_SQL = ", ".join(f"{'MAX' if c == 'max_ms' else 'SUM'}({c}) AS {c}" for c in _SUMS.split(", "))
_HOUR_FMT = "%Y-%m-%dT%H:00:00Z"


def _new() -> dict:
    return {"calls": 0, "ran": 0, **dict.fromkeys(_STATUSES, 0), "repeats": 0, "total_ms": 0, "max_ms": 0, "in_chars": 0,
            "out_chars": 0, "truncated": 0, "lat": [0, 0, 0, 0]}


def _fold(g: dict, r: dict) -> None:
    g["calls"] += r["calls"]
    if not r.get("other_cause"):
        if r["status"] in _STATUSES:
            g[r["status"]] += r["calls"]
        g["repeats"] += r["repeats"]
    for key in ("in_chars", "out_chars", "truncated"):
        g[key] += r[key]
    if r["status"] in _RAN:
        g["ran"] += r["calls"]
        g["total_ms"] += r["total_ms"]
        g["max_ms"] = max(g["max_ms"], r["max_ms"])
        for i, key in enumerate(("ms_lt100", "ms_lt1s", "ms_lt10s", "ms_ge10s")):
            g["lat"][i] += r[key]


def _ratio(a: int, b: int) -> float | None:
    return round(a / b, 4) if b else None


def _view(g: dict) -> dict:
    ran = g["ran"]
    lat = tuple(g["lat"])
    return {**{k: g[k] for k in ("calls", *_STATUSES, "repeats", "max_ms", "in_chars", "out_chars", "truncated")},
            "ran": ran, "failure_rate": _ratio(g["error"], ran), "exit_rate": _ratio(g["exit"], ran),
            "repeat_rate": _ratio(g["repeats"], g["error"] + g["exit"] + g["refused"]),
            # Payload totals include every outcome, unlike latency.
            "avg_in_chars": _ratio(g["in_chars"], g["calls"]), "avg_out_chars": _ratio(g["out_chars"], g["calls"]),
            "truncation_rate": _ratio(g["truncated"], g["calls"]),
            "avg_ms": round(g["total_ms"] / ran) if ran else None,
            "p50_ms": _est_percentile(lat, g["max_ms"], 0.5), "p95_ms": _est_percentile(lat, g["max_ms"], 0.95),
            "latency_buckets": dict(zip(("lt100", "lt1s", "lt10s", "ge10s"), lat))}


def _pick(view: dict, *keys: str) -> dict:
    return {k: view[k] for k in keys}


def _total(rows) -> dict:
    g = _new()
    for r in rows:
        _fold(g, r)
    return _view(g)


def _group(rows, key) -> dict:
    out: dict = {}
    for r in rows:
        _fold(out.setdefault(key(r), _new()), r)
    return out


def _delta(a, b):
    return None if a is None or b is None else round(a - b, 4)


def _stat_rows(day_bucket: bool, since: str, until: str) -> list[dict]:
    """Counts since <= hour < until, one row per bucket (hour or UTC day) and the row's dimensions, from the hourly
    table and, for day buckets, the daily one (a day is in only one of them)."""
    bucket = "SUBSTR(hour, 1, 10)" if day_bucket else "hour"
    sql = (f"SELECT {bucket} AS b, {_DIMS}, {_SUM_SQL} FROM {TABLE} WHERE hour >= ? AND hour < ?"
           f" GROUP BY {bucket}, {_DIMS}")
    args = (since, until)
    if day_bucket and _has_table(DAILY):
        # One snapshot: a concurrent rollup cannot show the same day twice.
        sql += (f" UNION ALL SELECT day AS b, {_DIMS}, {_SUM_SQL} FROM {DAILY} WHERE day >= ? AND day < ?"
                f" GROUP BY day, {_DIMS}")
        args += (since[:10], until[:10])
    rows = db.fetchall(sql, args)
    return [{**{k: str(v) for k, v in r.items() if k in ("b", *_DIMS.split(", "))},
             **{k: int(v or 0) for k, v in r.items() if k not in ("b", *_DIMS.split(", "))},
             "phase": str(r["phase"]) or "direct"} for r in rows]


def _judge(since: str, tool: str, model: str) -> dict:
    out = {"total": 0, "allow": 0, "ask": 0, "deny": 0, "cached": 0, "avg_ms": None, "by_tool": [], "recent": []}
    if not _has_table("judge_verdicts"):
        return out
    where, args = "created_at >= ?", [since]
    for column, value in (("tool", tool), ("model", model)):
        if value:
            where += f" AND {column}=?"
            args.append(value)
    verdicts = ", ".join(f"SUM(CASE WHEN verdict='{v}' THEN 1 ELSE 0 END) AS n_{v}" for v in ("allow", "ask", "deny"))
    total = db.fetchone(f"SELECT COUNT(*) AS total, {verdicts}, SUM(CASE WHEN cached<>0 THEN 1 ELSE 0 END) AS n_cached,"
                        f" AVG(ms) AS avg_ms FROM judge_verdicts WHERE {where}", args)
    out.update({"total": int(total["total"] or 0), "allow": int(total["n_allow"] or 0), "ask": int(total["n_ask"] or 0),
                "deny": int(total["n_deny"] or 0), "cached": int(total["n_cached"] or 0),
                "avg_ms": round(float(total["avg_ms"])) if total["avg_ms"] is not None else None})
    out["by_tool"] = [{"tool": str(r["tool"]), "total": int(r["total"]), "allow": int(r["n_allow"] or 0),
                       "ask": int(r["n_ask"] or 0), "deny": int(r["n_deny"] or 0)} for r in db.fetchall(
        f"SELECT tool, COUNT(*) AS total, {verdicts} FROM judge_verdicts WHERE {where} GROUP BY tool"
        " ORDER BY total DESC, tool", args)]
    for r in db.fetchall(
            "SELECT created_at, tool, verdict, answer, model, p_dangerous, p_secrets, ms, reasons FROM judge_verdicts"
            f" WHERE {where} ORDER BY created_at DESC, id DESC LIMIT 25", args):
        try:
            reasons = json.loads(r["reasons"])
        except (TypeError, ValueError):
            reasons = str(r["reasons"] or "")
        out["recent"].append({"created_at": str(r["created_at"]), "tool": str(r["tool"]), "verdict": str(r["verdict"]),
                              "answer": str(r["answer"]), "model": str(r["model"]), "p_dangerous": r["p_dangerous"],
                              "p_secrets": r["p_secrets"], "ms": int(r["ms"] or 0), "reasons": reasons})
    return out


def telemetry_analytics(*, range_id: str = "7d", tool: str = "", phase: str = "", mode: str = "", agent: str = "",
                        os: str = "", model: str = "", cause: str = "") -> dict:
    """One window of tool-call counts with the one before it, shaped for the admin telemetry page and the agent.

    range_id: 6h, 24h, 7d (hour buckets), 30d, 90d, 1y (day buckets), else 7d. The window ends with the current
    bucket and the prior window has the same length; both read the hourly table and, for day buckets, the daily one.
    Filters: phase is direct, code, code_bg, job or agent ('' = all calls: direct, code and code_bg, so background
    jobs and subagents are not counted twice with the call that moved them). cause filters failure counts, not
    call totals, so rates read as that cause's share of the calls.
    kpis, series, tools, models, tool_model_matrix and the by_* groups cover the phase scope; phase_split and jobs
    cover every phase; options ignore the filters; notes follow every filter but the cause. issues come from hourly
    rows (daily ones have no signature), so they reach back only storage.hourly_days, and cover all phases. Latency
    percentiles are estimated from the four latency buckets (_est_percentile); rows from before the buckets have none."""
    flush()
    range_id = range_id if range_id in RANGES else "7d"
    hours, grain = RANGES[range_id]
    now = datetime.now(timezone.utc)
    day = grain == "day"
    step = timedelta(days=1) if day else timedelta(hours=1)
    steps = hours // 24 if day else hours
    end = (now.replace(hour=0, minute=0, second=0, microsecond=0) if day else now.replace(minute=0, second=0, microsecond=0)) + step
    start = end - steps * step
    key_of = (lambda dt: dt.strftime("%Y-%m-%d")) if day else (lambda dt: dt.strftime(_HOUR_FMT))
    start_key = key_of(start)
    hourly_days = max(1, int(settings.tool_stats_hourly_days or 30))
    daily_days = max(hourly_days, int(settings.tool_stats_daily_days or 365))
    cutoff = now.date() - timedelta(days=daily_days if day else hourly_days)
    prior_start = start - steps * step
    # An incomplete comparison window (one day for 1y at default retention)
    # would turn ordinary volume into a large apparent jump.
    scan_start = prior_start if prior_start.date() >= cutoff else start
    rows = _stat_rows(day, scan_start.strftime(_HOUR_FMT), end.strftime(_HOUR_FMT))
    cur = [r for r in rows if r["b"] >= start_key]
    prior = [r for r in rows if r["b"] < start_key]
    phase = phase if phase in PHASES else ""

    def keep(r: dict) -> bool:
        return all(not want or r[col] == want for col, want in (
            ("tool", tool), ("mode", mode), ("agent", agent), ("os", os), ("model", model)))

    if cause:
        for r in rows:
            r["other_cause"] = r["status"] not in _FINE and _cause(r["status"], r["kind"]) != cause

    def scope(r: dict) -> bool:
        return r["phase"] == phase if phase else r["phase"] in PHASES[:3]

    ran_rows = [r for r in cur if r["status"] != "note"]
    base = [r for r in ran_rows if keep(r)]
    main = [r for r in base if scope(r)]
    main_prior = [r for r in prior if r["status"] != "note" and keep(r) and scope(r)]
    notes = [r for r in cur if r["status"] == "note" and keep(r) and (not phase or r["phase"] == phase)]
    now_view, then_view = _total(main), _total(main_prior)
    kpis = {**_pick(now_view, *_ROW_KEYS[:9], "failure_rate", "exit_rate", "repeats", "repeat_rate", "avg_ms", "p50_ms",
                    "p95_ms", "max_ms", "latency_buckets", *_PAYLOAD_KEYS),
            "calls_delta": round((now_view["calls"] - then_view["calls"]) / then_view["calls"], 4) if then_view["calls"] else None}
    for name in ("failure_rate", "exit_rate", "repeat_rate"):
        kpis[name + "_delta"] = _delta(now_view[name], then_view[name])

    by_bucket = _group(main, lambda r: r["b"])
    series = []
    for i in range(steps):
        point = start + i * step
        view = _view(by_bucket.get(key_of(point)) or _new())
        series.append({"at": point.strftime(_HOUR_FMT), **_pick(view, "calls", "ran", "ok", "error", "exit", "refused",
                       "not_run", "interrupted", "moved", "repeats", "failure_rate", "exit_rate")})

    def table(key, fields, label="key") -> list[dict]:
        groups = _group(main, key)
        return [{label: k, **_pick(_view(g), *fields)} for k, g in sorted(groups.items(), key=lambda item: -item[1]["calls"])]

    by_fields = ("calls", "ran", "ok", "error", "exit", "repeats", "failure_rate", "exit_rate", "avg_ms")
    by_tool_phase = _group(main, lambda r: (r["tool"], r["phase"]))
    tools = []
    for name, g in sorted(_group(main, lambda r: r["tool"]).items(), key=lambda item: -item[1]["calls"]):
        direct = _view(by_tool_phase.get((name, "direct")) or _new())
        code = _total([r for r in main if r["tool"] == name and r["phase"] in ("code", "code_bg")])
        tools.append({"tool": name, **_pick(_view(g), *_ROW_KEYS[:12], "avg_ms", "p50_ms", "p95_ms", "max_ms", *_PAYLOAD_KEYS),
                      "direct_calls": direct["calls"], "direct_failure_rate": direct["failure_rate"],
                      "code_calls": code["calls"], "code_failure_rate": code["failure_rate"]})
    tips: dict[str, int] = {}
    for r in notes:
        if r["tool"] == "tips":
            tips[r["model"]] = tips.get(r["model"], 0) + r["calls"]
    run_code = {m: g["calls"] for m, g in _group([r for r in main if r["tool"] == "run_code"], lambda r: r["model"]).items()}
    models = []
    for name, g in sorted(_group(main, lambda r: r["model"]).items(), key=lambda item: -item[1]["calls"]):
        rc = run_code.get(name, 0)
        models.append({"model": name, "family": family(name), **_pick(_view(g), *_ROW_KEYS[:9], "failure_rate", "exit_rate",
                       "repeats", "repeat_rate", "avg_ms", "p50_ms", "p95_ms", "max_ms"),
                       "run_code_calls": rc, "tips": tips.get(name, 0),
                       "tips_per_100": round(100 * tips.get(name, 0) / rc, 2) if rc else None})
    top_tools = [t["tool"] for t in tools[:15]]
    top_models = [m["model"] for m in models[:12]]
    cells: dict = {}
    for (name, m), g in _group(main, lambda r: (r["tool"], r["model"])).items():
        if name in top_tools and m in top_models:
            v = _view(g)
            cells.setdefault(name, {})[m] = _pick(v, "calls", "ran", "error", "exit", "failure_rate")

    used: dict[tuple, dict] = {}
    for r in base:
        tally = used.setdefault((r["tool"], r["phase"] in ("job", "agent")), {})
        name = r["model"] or "unknown"
        tally[name] = tally.get(name, 0) + r["calls"]
    issues: dict[tuple, dict] = {}
    for r in db.fetchall(
            f"SELECT tool, phase, mode, agent, os, model, status, kind, sig, SUM(calls) AS calls, SUM(repeats) AS repeats,"
            f" MIN(hour) AS first_at, MAX(hour) AS last_at FROM {TABLE} WHERE hour >= ? AND hour < ?"
            " AND status NOT IN ('ok', 'interrupted', 'moved', 'note')"
            " GROUP BY tool, phase, mode, agent, os, model, status, kind, sig",
            (start.strftime(_HOUR_FMT), end.strftime(_HOUR_FMT))):
        row = {k: str(r[k]) for k in ("tool", "mode", "agent", "os", "model", "status", "kind")}
        row["phase"] = str(r["phase"]) or "direct"
        if not keep(row) or (phase and row["phase"] != phase) or (cause and _cause(row["status"], row["kind"]) != cause):
            continue
        n = int(r["calls"] or 0)
        issue = issues.setdefault((row["tool"], row["phase"], row["status"], row["kind"], str(r["sig"])), {
            "tool": row["tool"], "phase": row["phase"], "status": row["status"], "kind": row["kind"], "sig": str(r["sig"]),
            "likely_cause": _cause(row["status"], row["kind"]), "n": 0, "repeats": 0, "first_at": str(r["first_at"]),
            "last_at": str(r["last_at"]), "modes": {}, "os": {}, "models": {}})
        issue["n"] += n
        issue["repeats"] += int(r["repeats"] or 0)
        issue["first_at"], issue["last_at"] = min(issue["first_at"], str(r["first_at"])), max(issue["last_at"], str(r["last_at"]))
        for field, value in (("modes", row["mode"] or "unknown"), ("os", row["os"] or "none"), ("models", row["model"] or "unknown")):
            issue[field][value] = issue[field].get(value, 0) + n
    for issue in issues.values():
        tally = used.get((issue["tool"], issue["phase"] in ("job", "agent")), {})
        hit = issue["models"]
        issue["models"] = {m: {"n": k, "of": tally.get(m, k), "rate": round(k / (tally.get(m) or k), 4)}
                           for m, k in sorted(hit.items(), key=lambda item: -item[1])}
        issue["spread"] = "one_model_used_it" if len(tally) < 2 else "all_models" if set(hit) >= set(tally) else "some_models"

    def counts(items) -> list[dict]:
        return [{"key": k, "n": n} for k, n in sorted(items.items(), key=lambda item: -item[1])]

    by_cause: dict[str, int] = {}
    by_kind: dict[str, int] = {}
    for r in main:
        if r.get("other_cause"):
            continue
        if r["status"] not in _FINE:
            by_cause[_cause(r["status"], r["kind"])] = by_cause.get(_cause(r["status"], r["kind"]), 0) + r["calls"]
        if r["status"] in ("error", "refused"):
            by_kind[r["kind"] or r["status"]] = by_kind.get(r["kind"] or r["status"], 0) + r["calls"]
    note_items: dict[tuple, dict] = {}
    for r in notes:
        item = note_items.setdefault((r["tool"], r["kind"]), {"key": f"{r['tool']}.{r['kind']}", "tool": r["tool"],
                                                              "kind": r["kind"], "n": 0, "by_model": {}})
        item["n"] += r["calls"]
        item["by_model"][r["model"] or "unknown"] = item["by_model"].get(r["model"] or "unknown", 0) + r["calls"]
    jobs = []
    for (name, ph), g in sorted(_group([r for r in base if r["phase"] in ("job", "agent")],
                                       lambda r: (r["tool"], r["phase"])).items(), key=lambda item: -item[1]["calls"]):
        jobs.append({"tool": name, "phase": ph, **_pick(_view(g), "calls", "ran", "ok", "error", "exit", "interrupted",
                                                         "failure_rate", "exit_rate", "avg_ms", "p50_ms", "p95_ms", "max_ms")})
    split = _group(base, lambda r: r["phase"])
    since = start.strftime("%Y-%m-%dT%H:%M:%SZ")

    def count_rows(table_: str) -> int:
        return int(db.fetchone(f"SELECT COUNT(*) AS n FROM {table_}")["n"] or 0)

    return {
        "generated_at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "range": {"id": range_id, "hours": hours, "bucket": grain, "start": since, "end": end.strftime("%Y-%m-%dT%H:%M:%SZ")},
        "filters": {"tool": tool, "phase": phase, "mode": mode, "agent": agent, "os": os, "model": model, "cause": cause},
        "options": {"tools": sorted({r["tool"] for r in ran_rows}), "phases": list(PHASES),
                    "models": sorted({r["model"] for r in ran_rows if r["model"]}),
                    "modes": sorted({r["mode"] for r in ran_rows if r["mode"]}),
                    "agents": sorted({r["agent"] for r in ran_rows if r["agent"]}),
                    "oses": sorted({r["os"] for r in ran_rows if r["os"]}),
                    "causes": sorted({_cause(r["status"], r["kind"]) for r in ran_rows if r["status"] not in _FINE})},
        "kpis": kpis,
        "series": series,
        "deploys": [{"sha": str(r["key"]).removeprefix("deployed:")[:12], "at": str(r["value"])} for r in db.fetchall(
            "SELECT key, value FROM schema_meta WHERE key LIKE 'deployed:%' AND value >= ? ORDER BY value", (since,))],
        "phase_split": {ph: _pick(_view(split.get(ph) or _new()), *_ROW_KEYS[:9], "failure_rate", "exit_rate", "repeats",
                                  "avg_ms", "p50_ms", "p95_ms", "max_ms", *_PAYLOAD_KEYS)
                        for ph in PHASES},
        "tools": tools,
        "models": models,
        "tool_model_matrix": {"tools": top_tools, "models": top_models, "cells": cells},
        "issues": sorted(issues.values(), key=lambda item: -item["n"])[:ISSUES],
        "by_cause": counts(by_cause),
        "by_kind": counts(by_kind),
        "by_mode": table(lambda r: r["mode"] or "unknown", by_fields),
        "by_agent": table(lambda r: r["agent"] or "unknown", by_fields),
        "by_os": table(lambda r: r["os"] or "none", by_fields),
        "by_source": table(lambda r: r["source"] or "unknown", by_fields),
        "notes": sorted(note_items.values(), key=lambda item: -item["n"]),
        "jobs": jobs,
        "judge": _judge(since, tool, model),
        "storage": {"hourly_rows": count_rows(TABLE), "daily_rows": count_rows(DAILY) if _has_table(DAILY) else 0,
                    "failure_rows": count_rows("tool_failures"), "hourly_days": hourly_days,
                    "daily_days": daily_days},
    }
