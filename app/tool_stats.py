"""Hourly counts of dashboard tool calls: how each tool fared, and how the
model used run_code.

tool_failures keeps the detail of each failed call; this keeps the counts
behind them: one row per UTC hour, tool, phase, mode, agent, os, source,
model, status, kind and signature, with call counts, summed and longest
latency, argument and output size, and repeats (calls that hit a failure
their run had already hit: the model did not learn from the error). No user,
thread, arguments or output are stored.

mode: chat, coding or code_only (file and shell tools only inside run_code).
agent: main, sub (a subagent), auto (scheduled or unattended) or assistant.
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
Counting never raises into a chat stream.
"""
from __future__ import annotations

import asyncio
import logging
import re
import threading
import time
from collections import OrderedDict
from datetime import datetime, timedelta, timezone

from . import db
from .tool_failures import classify

logger = logging.getLogger(__name__)

FLUSH_S = 10
RETENTION_DAYS = 365
PRUNE_S = 6 * 3600
ISSUES = 50
TABLE = "tool_call_stats"
# Runs whose failures are remembered, to count repeats.
RUNS = 2048

_lock = threading.Lock()
# (hour, tool, phase, mode, agent, os, source, model, status, kind, sig)
#   -> [calls, total_ms, max_ms, in_chars, out_chars, truncated, repeats]
_pending: dict[tuple, list[int]] = {}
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
# Commands around the one that failed: cd, set, a pipe's tail (PowerShell's too). The program is the last other one.
_PLUMBING = frozenset({"cd", "set", "export", "source", ".", "echo", "true", "sleep", "tail", "head", "tee", "cat", "exit",
                       "out-string", "out-null", "out-host", "select-object", "sort-object", "where-object",
                       "foreach-object", "format-table", "format-list", "measure-object", "write-output", "write-host",
                       "tee-object"})
# "&" is PowerShell's call operator: & "C:\\…\\py.exe" runs py.
_WRAPPERS = ("sudo", "env", "time", "nohup", "exec", "command", "&")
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
    line = _helper_call.sub(r"\1: ", line, count=1)
    for pattern, replacement in _SCRUB:
        line = pattern.sub(replacement, line)
    return " ".join(line.split())[:128]


def program(command) -> str:
    """The program a failed command most likely failed in: the last of its commands that is not plumbing (cd,
    set, a pipe's tail), without variables, wrappers (sudo, env) or path; "<cmd>" when that is no plain name."""
    names = []
    text = _HEREDOC.sub(lambda m: f"<<{m.group(2)}{m.group(3)}", str(command or ""))
    # A quoted program path is one word: "C:\Program Files\x\py.exe".
    text = re.sub(r"([\"'])([^\"'\n]*)\1", lambda m: m.group(2).replace(" ", "_"), text)
    for part in re.split(r"&&|\|\||[;|\n]", text):
        words = [word for word in part.split() if not re.match(r"^\w+=", word)]
        if len(words) > 2 and words[0].startswith("$") and words[1] == "=":
            # PowerShell: $out = git push
            words = words[2:]
        while words and (words[0] in _WRAPPERS or words[0] in _KEYWORDS):
            words.pop(0)
        if not words or words[0] in _HEADERS or (len(words) == 1 and words[0].rstrip(")") in _CLOSERS):
            continue
        if name := re.sub(r"\.exe$", "", re.split(r"[/\\]", words[0].lstrip("({"))[-1], flags=re.I):
            names.append(name)
    plain = [n for n in names if re.fullmatch(r"[A-Za-z0-9_.+-]{1,32}", n)]
    return next((n for n in reversed(plain) if n.lower() not in _PLUMBING), plain[-1] if plain else "<cmd>")


def exit_bucket(code: int, os: str = "") -> str:
    """1, 2 (misuse), 124 (timeout's), 126 (not executable), 127 (not found), signal (129-255 on a POSIX host),
    win (below 0 or over 255: a Windows status such as 0xC0000005, never a POSIX exit) or other."""
    if code in (1, 2, 124, 126, 127):
        return str(code)
    if code < 0 or code > 255:
        return "win"
    return "signal" if code > 128 and os != "windows" else "other"


def _no_match(command, code) -> bool:
    from .code_mode import no_match

    return no_match(command, code)


def context(diag: dict | None, session: dict | None, *, coding: bool = False) -> dict:
    """The run-level dimensions of a call's counts: model, source, run (for repeats; never stored), mode, agent."""
    diag, session = diag or {}, session or {}
    requester = session.get("requester") if isinstance(session.get("requester"), dict) else {}
    return {
        "model": str(diag.get("model") or ""),
        "source": str(diag.get("source_type") or ""),
        "run": str(diag.get("run_id") or session.get("run_id") or ""),
        "mode": "code_only" if session.get("code_only") else "coding" if session.get("coding") or coding else "chat",
        "agent": ("assistant" if session.get("assistant") else "sub" if requester.get("role") == "subagent"
                  else "auto" if session.get("unattended") else "main"),
    }


def os_name(agent_os) -> str:
    """A host's agent_os as one word: windows, macos, linux, ... ('' unknown)."""
    low = str(agent_os or "").strip().lower()
    return "windows" if low.startswith("win") else "macos" if low.startswith(("darwin", "mac")) else low[:16]


def count(name: str, status: str, *, kind: str = "", sig: str = "", phase: str = "", model: str = "", mode: str = "",
          agent: str = "", os: str = "", source: str = "", run: str = "", ms=0, in_chars=0, out_chars=0,
          truncated: bool = False, n: int = 1) -> None:
    """Add n calls (or notes) to one row. Never raises; never waits on the database."""
    global _flushed, _task
    try:
        tool = re.sub(r"[^\w.$:-]", "", str(name or ""))[:64] or "unknown"
        status, kind, sig = str(status)[:16], str(kind or "")[:32], str(sig or "")[:128]
        key = (_hour(), tool, str(phase)[:16], str(mode)[:16], str(agent)[:16], str(os)[:16], str(source)[:32],
               str(model or "")[:255], status, kind, sig)
        ms, in_chars, out_chars = (max(0, int(v or 0)) for v in (ms, in_chars, out_chars))
        with _lock:
            repeats = 0
            if run and status in ("error", "exit", "refused"):
                # The same failure again in one run: the model did not act on what the first one told it.
                seen = _seen.setdefault(run, set())
                _seen.move_to_end(run)
                repeats = n if (tool, status, kind, sig) in seen else n - 1
                seen.add((tool, status, kind, sig))
                while len(_seen) > RUNS:
                    _seen.popitem(last=False)
            row = _pending.setdefault(key, [0, 0, 0, 0, 0, 0, 0])
            row[0] += n
            row[1] += ms
            row[2] = max(row[2], ms)
            row[3] += in_chars
            row[4] += out_chars
            row[5] += 1 if truncated else 0
            row[6] += repeats
        if time.monotonic() - _flushed >= FLUSH_S and (_task is None or _task.done()):
            _flushed = time.monotonic()
            _task = asyncio.get_running_loop().create_task(asyncio.to_thread(flush))
    except Exception:
        logger.debug("tool stats skipped", exc_info=True)


def record(name: str, trace: dict | None, *, phase: str = "", latency_ms: int | None = None, in_chars: int = 0,
           **ctx) -> None:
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
        elif status == "error":
            kind = classify(str(trace.get("error") or ""), kind=kind)
            # run_code sets sig (and stats_kind) where its error text quotes a command or a failed call's subject.
            kind = str(trace.get("stats_kind") or kind)
            sig = str(trace.get("sig") or "") or ("" if kind == "command_failed" else signature(trace.get("error")))
        elif (name == "run_terminal_command" and type(code) is int and code != 0
              and not _no_match(trace.get("command"), code)):
            status, kind, sig = "exit", exit_bucket(code, ctx.get("os", "")), program(trace.get("command"))
        else:
            status, kind = "ok", ""
        count(name, status, kind=kind, sig=sig, phase=phase, ms=latency_ms, in_chars=in_chars,
              out_chars=trace.get("output_chars"), truncated=bool(trace.get("truncated")), **ctx)
    except Exception:
        logger.debug("tool stats skipped", exc_info=True)


def note(name: str, kind: str, *, phase: str = "", n: int = 1, **ctx) -> None:
    """Count something about calls that is not a call (status note)."""
    ctx.pop("run", None)
    count(name, "note", kind=kind, phase=phase, n=n, **ctx)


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
                f"""INSERT INTO {TABLE} (hour, tool, phase, mode, agent, os, source, model, status, kind, sig,
                     calls, total_ms, max_ms, in_chars, out_chars, truncated, repeats)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(hour, tool, phase, mode, agent, os, source, model, status, kind, sig) DO UPDATE SET
                     calls=calls+excluded.calls, total_ms=total_ms+excluded.total_ms,
                     max_ms=MAX(max_ms, excluded.max_ms), in_chars=in_chars+excluded.in_chars,
                     out_chars=out_chars+excluded.out_chars, truncated=truncated+excluded.truncated,
                     repeats=repeats+excluded.repeats""",
                batch,
            )
            if time.monotonic() - _pruned >= PRUNE_S:
                conn.execute(f"DELETE FROM {TABLE} WHERE hour < ?", (_hour(RETENTION_DAYS * 24),))
                _pruned = time.monotonic()
    except Exception:
        # shortcut: a failed batch is dropped, not retried (counts, not records); requeue it if outages must not lose any.
        logger.warning("tool stats: dropped a batch of %d rows", len(batch), exc_info=True)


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
    "fuse": ("internal_exception", "worker", "busy", "unavailable"),
    "model": ("malformed_call", "unknown_tool", "tool_not_loaded", "invalid_arguments", "no_valid_query", "over_call_cap",
              "not_allowed", "not_found", "unknown_skill", "refused", "code_error", "timeout", "memory", "cpu", "firehose",
              "unknown_helper", "bad_args", "args_not_object", "args_too_big", "run_ended", "not_in_background",
              "over_result_budget", "not_in_mode", "truncated_call", "too_large", "not_text"),
    "command": ("command_failed", "timed_out"),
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
    that ran (ok + error + exit); repeats are failures their run had already hit. jobs: how background commands and
    monitors ended. issues: the commonest non-ok outcomes, each with its signature, first and last hour,
    likely_cause (who most likely has to act, by its kind: _CAUSES), repeats, its split by mode and os, per model
    its count, that model's calls of the tool (of) and the rate, and spread: all_models (every model that used the
    tool hit it: look at Fuse, the tool or the shared prompt), some_models (look at those models and how they are
    prompted) or one_model_used_it (nothing to compare yet). notes: what run_code and the harness's tips counted,
    per model. deploys: when each release started running in the window, to tell before a fix from after it."""
    flush()
    hours = max(1, min(int(hours), 24 * 365))
    since = _hour(hours)
    rows = db.fetchall(
        f"""SELECT tool, phase, mode, agent, os, source, model, status, kind, sig, SUM(calls) AS calls,
                  SUM(total_ms) AS total_ms, MAX(max_ms) AS max_ms, SUM(repeats) AS repeats,
                  MIN(hour) AS first_hour, MAX(hour) AS last_hour
           FROM {TABLE} WHERE hour >= ? GROUP BY tool, phase, mode, agent, os, source, model, status, kind, sig""",
        (since,),
    )
    groups = ("by_tool", "by_model", "by_family", "by_mode", "by_agent", "by_os", "by_source", "by_phase")
    out: dict = {"hours": hours, "calls": 0, **{g: {} for g in groups}, "by_tool_model": {}, "by_kind": {}, "jobs": {},
                 "issues": [], "notes": {}, "deploys": []}
    issues: dict[tuple, dict] = {}
    # (tool, 'job' or 'call') -> {model: its calls of that tool}: what an issue's count is out of.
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
        tally = used.setdefault((tool, "job" if phase == "job" else "call"), {})
        tally[model] = tally.get(model, 0) + n
        if phase == "job":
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
