"""Hourly counts of dashboard tool calls: how each tool fared, and how the
model used run_code.

tool_failures keeps the detail of each failed call; this keeps the counts
behind them: one row per UTC hour, tool, phase, model, status, kind and
signature, with call counts, summed and longest latency, and argument and
output size. No user, thread, arguments or output are stored. A signature is
an error's first line with quoted text, paths, URLs, addresses, numbers, ids
and a failed helper call's subject replaced (words of the message itself
remain, such as an undefined name), or a failed command's program name.

phase: '' a direct call; 'code' a call a run_code snippet made; 'code_bg' one
it made after it moved to the background; 'job' how a background command or
monitor ended.
status: ok; error (the tool failed: kind is its tool_failures bucket); exit (a
command ran and exited non-zero, a search's no-match aside: kind is the exit
code's bucket, sig the program); interrupted; not_run (held back by the step
gate or a snippet's own ordering); refused (run_code refused a helper call
before it became one: kind says why); note (something about calls, not a call:
kind names it, such as run_code's promise_text or a tip the harness gave).

Counts are kept in memory and written as one sorted upsert batch at most every
FLUSH_S seconds, off the event loop; summary() and shutdown flush the rest.
Counting never raises into a chat stream.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone

from . import db
from .tool_failures import classify

logger = logging.getLogger(__name__)

FLUSH_S = 10
RETENTION_DAYS = 365
PRUNE_S = 6 * 3600
ISSUES = 50

_lock = threading.Lock()
# (hour, tool, phase, model, status, kind, sig) -> [calls, total_ms, max_ms, in_chars, out_chars, truncated]
_pending: dict[tuple, list[int]] = {}
_flushed = time.monotonic()
_pruned = -PRUNE_S
_task: asyncio.Future | None = None

_SCRUB = (
    # A property read keeps the property: "(reading 'split')" says what the code took for granted.
    (re.compile(r"\(reading '([A-Za-z_$][\w$]{0,30})'\)"), r"(reading \1)"),
    (re.compile(r"\b[a-z][a-z0-9+.-]*://\S+", re.I), "<url>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
    (re.compile(r"'[^']*'|\"[^\"]*\"|`[^`]*`"), "<s>"),
    (re.compile(r"(?:[A-Za-z]:)?[\w.~-]*[/\\][^\s,;:)\]]*"), "<path>"),
    (re.compile(r"\b(?=[0-9a-f]*\d)[0-9a-f]{8,}\b", re.I), "<id>"),
    (re.compile(r"\b\d+(?:\.\d+)*\b"), "<n>"),
    (re.compile(r"\S{41,}"), "<long>"),
)
_helper_call: re.Pattern | None = None
# Commands around the one that failed: cd, set, a pipe's tail (PowerShell's too). The program is the last other one.
_PLUMBING = frozenset({"cd", "set", "export", "source", ".", "echo", "true", "sleep", "tail", "head", "tee", "cat",
                       "out-string", "out-null", "out-host", "select-object", "sort-object", "where-object",
                       "foreach-object", "format-table", "format-list", "measure-object", "write-output", "write-host",
                       "tee-object"})
_WRAPPERS = ("sudo", "env", "time", "nohup", "exec", "command")
# Shell words before a command (if, do, ...), or a whole part that only closes or opens a block (done, fi, for x in y).
_KEYWORDS = ("if", "then", "else", "elif", "do", "while", "until", "!", "{")
_CLOSERS = frozenset({"fi", "done", "esac", "}", "then", "do", "else"})
_HEADERS = ("for", "case", "select", "function")
# A heredoc's body is input, not commands: "python3 - <<'PY' ... PY" ran python3, not PY.
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)(\w+)\1([^\n]*)\n.*?\n\s*\2[ \t]*(?=\n|$)", re.S)
_RAN = ("ok", "error", "exit")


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
    line = _helper_call.sub(r"\1: ", line, count=1)
    for pattern, replacement in _SCRUB:
        line = pattern.sub(replacement, line)
    return " ".join(line.split())[:128]


def program(command) -> str:
    """The program a failed command most likely failed in: the last of its commands that is not plumbing (cd,
    set, a pipe's tail), without variables, wrappers (sudo, env) or path; "<cmd>" when that is no plain name."""
    names = []
    text = _HEREDOC.sub(lambda m: f"<<{m.group(2)}{m.group(3)}", str(command or ""))
    for part in re.split(r"&&|\|\||[;|\n]", text):
        words = [word for word in part.split() if not re.match(r"^\w+=", word)]
        while words and (words[0] in _WRAPPERS or words[0] in _KEYWORDS):
            words.pop(0)
        if not words or words[0] in _HEADERS or (len(words) == 1 and words[0].rstrip(")") in _CLOSERS):
            continue
        if name := words[0].lstrip("({").rsplit("/", 1)[-1]:
            names.append(name)
    name = next((n for n in reversed(names) if n.lower() not in _PLUMBING), names[-1] if names else "")
    return name if re.fullmatch(r"[A-Za-z0-9_.+-]{1,32}", name) else "<cmd>"


def exit_bucket(code: int) -> str:
    """1, 2 (misuse), 124 (timeout's), 126 (not executable), 127 (not found), signal (over 128) or other."""
    return str(code) if code in (1, 2, 124, 126, 127) else "signal" if code > 128 else "other"


def _no_match(command, code) -> bool:
    from .code_mode import no_match

    return no_match(command, code)


def count(name: str, status: str, *, kind: str = "", sig: str = "", phase: str = "", model: str = "", ms=0,
          in_chars=0, out_chars=0, truncated: bool = False, n: int = 1) -> None:
    """Add n calls (or notes) to one row. Never raises; never waits on the database."""
    global _flushed, _task
    try:
        key = (_hour(), re.sub(r"[^\w.$:-]", "", str(name or ""))[:64] or "unknown", str(phase)[:16],
               str(model or "")[:255], str(status)[:16], str(kind or "")[:32], str(sig or "")[:128])
        ms, in_chars, out_chars = (max(0, int(v or 0)) for v in (ms, in_chars, out_chars))
        with _lock:
            row = _pending.setdefault(key, [0, 0, 0, 0, 0, 0])
            row[0] += n
            row[1] += ms
            row[2] = max(row[2], ms)
            row[3] += in_chars
            row[4] += out_chars
            row[5] += 1 if truncated else 0
        if time.monotonic() - _flushed >= FLUSH_S and (_task is None or _task.done()):
            _flushed = time.monotonic()
            _task = asyncio.get_running_loop().create_task(asyncio.to_thread(flush))
    except Exception:
        logger.debug("tool stats skipped", exc_info=True)


def record(name: str, trace: dict | None, *, phase: str = "", model: str = "", latency_ms: int | None = None,
           in_chars: int = 0) -> None:
    """Count one settled call from its trace."""
    try:
        trace = trace or {}
        status, kind, code, sig = str(trace.get("status") or ""), str(trace.get("kind") or ""), trace.get("exit_code"), ""
        if kind == "not_run":
            status, kind = "not_run", ""
        elif status == "interrupted":
            kind = classify(str(trace.get("error") or ""), kind=kind)
        elif status == "error":
            kind = classify(str(trace.get("error") or ""), kind=kind)
            # A failed sh's text quotes its command: run_code puts the exit and program in sig instead.
            sig = str(trace.get("sig") or "") if kind == "command_failed" else signature(trace.get("error"))
        elif (name == "run_terminal_command" and type(code) is int and code != 0
              and not _no_match(trace.get("command"), code)):
            status, kind, sig = "exit", exit_bucket(code), program(trace.get("command"))
        else:
            status, kind = "ok", ""
        count(name, status, kind=kind, sig=sig, phase=phase, model=model, ms=latency_ms, in_chars=in_chars,
              out_chars=trace.get("output_chars"), truncated=bool(trace.get("truncated")))
    except Exception:
        logger.debug("tool stats skipped", exc_info=True)


def note(name: str, kind: str, *, model: str = "", phase: str = "", n: int = 1) -> None:
    """Count something about calls that is not a call (status note)."""
    count(name, "note", kind=kind, model=model, phase=phase, n=n)


def job(rec: dict) -> None:
    """Count how a background command or monitor ended (phase 'job'; a command_jobs record)."""
    try:
        name = "monitor" if rec.get("kind") == "monitor" else "run_terminal_command"
        state, code, kind, sig = str(rec.get("status") or ""), rec.get("exit_code"), "", ""
        if state == "completed" and type(code) is int and code != 0 and not _no_match(rec.get("command"), code):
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
                """INSERT INTO tool_stats_hourly (hour, tool, phase, model, status, kind, sig,
                     calls, total_ms, max_ms, in_chars, out_chars, truncated)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(hour, tool, phase, model, status, kind, sig) DO UPDATE SET
                     calls=calls+excluded.calls, total_ms=total_ms+excluded.total_ms,
                     max_ms=MAX(max_ms, excluded.max_ms), in_chars=in_chars+excluded.in_chars,
                     out_chars=out_chars+excluded.out_chars, truncated=truncated+excluded.truncated""",
                batch,
            )
            if time.monotonic() - _pruned >= PRUNE_S:
                conn.execute("DELETE FROM tool_stats_hourly WHERE hour < ?", (_hour(RETENTION_DAYS * 24),))
                _pruned = time.monotonic()
    except Exception:
        # shortcut: a failed batch is dropped, not retried (counts, not records); requeue it if outages must not lose any.
        logger.warning("tool stats: dropped a batch of %d rows", len(batch), exc_info=True)


def _add(group: dict, key: str, status: str, row) -> None:
    g = group.setdefault(key, {"calls": 0, "ok": 0, "error": 0, "exit": 0, "interrupted": 0, "not_run": 0,
                               "refused": 0, "total_ms": 0, "max_ms": 0})
    n = int(row["calls"] or 0)
    g["calls"] += n
    g[status] = g.get(status, 0) + n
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
# provider; limit: a Fuse-side limit; user: the user's decision; cascade: held back by an earlier failure.
_CAUSES = {
    "fuse": ("internal_exception", "worker", "busy", "unavailable"),
    "model": ("malformed_call", "unknown_tool", "tool_not_loaded", "invalid_arguments", "no_valid_query", "over_call_cap",
              "not_allowed", "not_found", "unknown_skill", "refused", "code_error", "timeout", "memory", "cpu", "firehose",
              "unknown_helper", "bad_args", "args_not_object", "args_too_big", "run_ended", "not_in_background",
              "over_result_budget"),
    "command": ("command_failed", "timed_out"),
    "environment": ("upstream_error", "vault_locked", "lost", "failed"),
    "limit": ("budget_exhausted", "rate_limited"),
    "user": ("permission_denied",),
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

    by_tool, by_model, by_phase and by_tool_model (tool, then model) hold the calls: failure_rate is error and
    exit_rate exit, each over the calls that ran (ok + error + exit). jobs: how background commands and monitors
    ended. issues: the commonest non-ok outcomes, each with its signature, first and last hour, likely_cause (who
    most likely has to act, by its kind: _CAUSES), per model its count, that model's calls of the tool (of) and
    the rate, and spread: all_models (every model that used the tool hit it: look at Fuse, the tool or the shared
    prompt), some_models (look at those models and how they are prompted) or one_model_used_it (nothing to compare
    yet). notes: what run_code and the harness's tips counted, per model. deploys: when each release started
    running in the window, to tell before a fix from after it."""
    flush()
    hours = max(1, min(int(hours), 24 * 365))
    since = _hour(hours)
    rows = db.fetchall(
        """SELECT tool, phase, model, status, kind, sig, SUM(calls) AS calls, SUM(total_ms) AS total_ms,
                  MAX(max_ms) AS max_ms, MIN(hour) AS first_hour, MAX(hour) AS last_hour
           FROM tool_stats_hourly WHERE hour >= ? GROUP BY tool, phase, model, status, kind, sig""",
        (since,),
    )
    out: dict = {"hours": hours, "calls": 0, "by_tool": {}, "by_model": {}, "by_phase": {}, "by_tool_model": {},
                 "by_kind": {}, "jobs": {}, "issues": [], "notes": {}, "deploys": []}
    issues: dict[tuple, dict] = {}
    # (tool, 'job' or 'call') -> {model: its calls of that tool}: what an issue's count is out of.
    used: dict[tuple, dict] = {}
    for r in rows:
        n, status, tool, kind, sig = int(r["calls"] or 0), str(r["status"]), str(r["tool"]), str(r["kind"]), str(r["sig"])
        model, phase = str(r["model"] or "unknown"), str(r["phase"] or "direct")
        if status == "note":
            item = out["notes"].setdefault(f"{tool}.{kind}", {"n": 0, "by_model": {}})
            item["n"] += n
            item["by_model"][model] = item["by_model"].get(model, 0) + n
            continue
        tally = used.setdefault((tool, "job" if phase == "job" else "call"), {})
        tally[model] = tally.get(model, 0) + n
        if phase == "job":
            _add(out["jobs"], tool, status, r)
        else:
            out["calls"] += n
            for group, key in (("by_tool", tool), ("by_model", model), ("by_phase", phase)):
                _add(out[group], key, status, r)
            _add(out["by_tool_model"].setdefault(tool, {}), model, status, r)
            if status == "error":
                out["by_kind"][kind] = out["by_kind"].get(kind, 0) + n
        if status not in ("ok", "interrupted"):
            issue = issues.setdefault((tool, phase, status, kind, sig), {
                "tool": tool, "phase": phase, "status": status, "kind": kind, "sig": sig,
                "likely_cause": _cause(status, kind), "n": 0, "first_hour": str(r["first_hour"]),
                "last_hour": str(r["last_hour"]), "models": {}})
            issue["n"] += n
            issue["first_hour"] = min(issue["first_hour"], str(r["first_hour"]))
            issue["last_hour"] = max(issue["last_hour"], str(r["last_hour"]))
            issue["models"][model] = issue["models"].get(model, 0) + n
    for group in ("by_tool", "by_model", "by_phase", "jobs"):
        out[group] = _rates(out[group])
    out["by_tool_model"] = {tool: _rates(models) for tool, models in out["by_tool_model"].items()}
    for issue in issues.values():
        tally = used.get((issue["tool"], "job" if issue["phase"] == "job" else "call"), {})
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
