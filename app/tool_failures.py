"""Durable log of failed dashboard tool calls.

Every failed tool call in the dashboard chat loop lands here with the model,
arguments, error text, and a coarse root-cause kind, so failures can later be
batch-analyzed (by a human or another LLM) to tell apart model errors, prompt
gaps, Fuse bugs, and ordinary upstream outages. Consumed via the admin JSON
endpoint GET /admin/tool-failures, whose top-level shape is analysis_pack().
Writes are best effort and must never break a chat stream.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta, timezone

from . import db

logger = logging.getLogger(__name__)

RETENTION_ROWS = 5_000
# Rows hold arguments, reasoning and the user's request: kept no longer than this.
RETENTION_DAYS = 30
PRUNE_EVERY = 250

ARGUMENTS_MAX = 4_000
TRACE_MAX = 6_000
ERROR_MAX = 600
REASONING_MAX = 2_000
USER_TEXT_MAX = 400
EXCEPTION_MAX = 2_000

# Root-cause buckets. The runtime sets precise kinds at each failure site;
# classify() recovers them for traces that only carry an error string.
KINDS = (
    "internal_exception",  # Fuse bug: exception inside the executor
    "interrupted",  # client disconnect or run cancel mid-tool
    "over_call_cap",  # model emitted more calls than one round accepts
    "malformed_call",  # model emitted a call with no function name
    "unknown_tool",  # model hallucinated a tool name (prompt gap or model error)
    "tool_not_loaded",  # coding catalog: tool used before search_tools loaded it
    "invalid_arguments",  # arguments were not a valid JSON object
    "no_valid_query",  # web_search with no usable query after sanitizing
    "budget_exhausted",  # per-turn search/fetch budget spent
    "not_allowed",  # private/blocked address or non-HTTPS URL
    "permission_denied",  # user, Jev or an unattended run refused a location
    "rate_limited",  # Fuse-side search/read rate limit
    "upstream_error",  # provider or target site failed; not the model's fault
    "not_found",  # a path, job, subagent, child, host alias or page (HTTP 404) that does not exist (most often guessed)
    "not_in_mode",  # code-only: a file or shell tool called directly instead of inside run_code
    "truncated_call",  # the model's reply was cut off inside a call's arguments, so it never ran
    "too_large",  # the model read a file or line too large to return whole (it should page or grep)
    "not_text",  # the model read a binary or non-UTF-8 file as text
    "judge_denied",  # Auto mode's permission judge (Jev) refused it, not the user
    "outdated_connector",  # the host's connector lacks what the call needs: update it
    "unsafe_temp",  # the Fuse temp dir on the host is not this account's own: Fuse refused to use it
    "unknown_skill",  # load_skill for a skill the user does not have
    "refused",  # catalog refused to add the tool (load cap)
    "unavailable",  # feature unavailable in this context (e.g. spawn)
    "vault_locked",  # host tools while the vault is locked
    # run_code: kept as set, since the error text quotes the code's failed call or a command's output.
    "code_error",  # the code threw (a bug in it, or a failed call it did not catch)
    "command_failed",  # an sh command in the code exited non-zero: the command failed, not the code
    "timeout",  # the code ran past its deadline
    "memory",  # the code used its heap
    "cpu",  # the code used its CPU limit (most often an endless loop)
    "worker",  # the code runner stopped unexpectedly: Fuse or the server, not the model
    "busy",  # every code runner slot was taken: server load, not the model
    "tool_error",  # anything else
)

_TEXT_HINTS = (
    # The Auto-mode judge's refusal, before the user's.
    ("denied by jev", "judge_denied"),
    # Before "timed out": a timed-out permission ask is a denial, not an outage.
    ("permission denied", "permission_denied"),
    ("permission request timed out", "permission_denied"),
    ("permission cannot be requested", "permission_denied"),
    ("unknown tool", "unknown_tool"),
    ("not loaded", "tool_not_loaded"),
    ("invalid json", "invalid_arguments"),
    ("invalid pattern", "invalid_arguments"),
    ("is required", "invalid_arguments"),
    ("invalid include", "invalid_arguments"),
    ("regex parse", "invalid_arguments"),
    ("unclosed group", "invalid_arguments"),
    ("missing closing parenthesis", "invalid_arguments"),
    ("error parsing regexp", "invalid_arguments"),
    ("is not unique", "invalid_arguments"),
    ("are identical", "invalid_arguments"),
    ("must be", "invalid_arguments"),
    ("larger than", "too_large"),
    ("longer than the connector", "too_large"),
    ("read scan exceeds", "too_large"),
    ("not utf-8", "not_text"),
    ("requires read_binary support", "outdated_connector"),
    ("update the connector", "outdated_connector"),
    ("refusing to use the fuse temp dir", "unsafe_temp"),
    ("connector restarted", "upstream_error"),
    ("no valid query", "no_valid_query"),
    ("budget", "budget_exhausted"),
    ("rate limit", "rate_limited"),
    ("not an allowed public", "not_allowed"),
    ("domain is not allowed", "not_allowed"),
    ("refused", "not_allowed"),
    ("non-public", "not_allowed"),
    ("outside the project", "not_allowed"),
    ("vault locked", "vault_locked"),
    ("not found", "not_found"),
    ("job not found", "not_found"),
    ("subagent not found", "not_found"),
    ("unknown host", "not_found"),
    ("no such file", "not_found"),
    ("does not exist", "not_found"),
    ("cannot find path", "not_found"),
    # Windows: "The system cannot find the path specified." / "... the file specified."
    ("cannot find the path", "not_found"),
    ("cannot find the file", "not_found"),
    ("spawn is not available", "unavailable"),
    ("agent is offline", "unavailable"),
    ("unknown skill", "unknown_skill"),
    ("timed out", "upstream_error"),
    ("timeout", "upstream_error"),
    ("agent is busy", "upstream_error"),
)


def _clip(value, limit: int) -> str:
    if value is None:
        return ""
    return str(value)[:limit]


# Secrets in a failure's text, whatever the user protected or not: provider keys, JWTs, private keys, a password in a
# URL, and the value after a secret-named key (password=..., token: ..., Bearer ...).
_SECRET_TEXT = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$)", re.S), "<private key>"),
    (re.compile(r"eyJ[\w-]{8,}\.eyJ[\w-]{8,}\.[\w-]{16,}"), "<jwt>"),
    (re.compile(r"(?<![\w-])(?:sk-(?:ant-|or-|proj-|svcacct-|admin-)?[\w-]{20,}|gh[pousr]_\w{36}|github_pat_\w{70,}"
                r"|glpat-[\w-]{20,}|(?:AKIA|ASIA)[A-Z0-9]{16}|xox[abposr]-[\w-]{10,}|(?:sk|rk)_(?:live|test)_\w{20,}"
                r"|AIza[\w-]{35}|hf_\w{30,}|npm_\w{36})"), "<secret>"),
    (re.compile(r"(://[^/\s:@\"']+:)[^@\s\"']+@"), r"\1<secret>@"),
    (re.compile(r"(?i)\b(bearer\s+)[\w.~+/=-]{8,}"), r"\1<secret>"),
    (re.compile(r"(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|auth)"
                r"[\w-]*\\?[\"']?\s*[=:]\s*\\?[\"']?)[^\s\"'\\&,;]{4,}"), r"\1<secret>"),
)


def scrub(text: str) -> str:
    """text with likely secrets replaced (a heuristic: the user's protected values are masked before this)."""
    for pattern, replacement in _SECRET_TEXT:
        text = pattern.sub(replacement, text)
    return text


def _hours_ago(hours: int) -> str:
    stamp = datetime.now(timezone.utc) - timedelta(hours=max(1, hours))
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def prune(*, now: datetime | None = None) -> int:
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(days=RETENTION_DAYS)
    return int(db.execute("DELETE FROM tool_failures WHERE created_at < ?",
                          (cutoff.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),)).rowcount or 0)


def classify(error: str, kind: str = "", name: str = "") -> str:
    kind = (kind or "").strip()
    low = (error or "").lower()
    if kind == "permission_denied" and "denied by jev" in low:
        return "judge_denied"
    # tool_error is a site's "anything else": the text may still say what it was.
    if kind in KINDS and kind != "tool_error":
        return kind
    if not low:
        return "tool_error"
    for needle, bucket in _TEXT_HINTS:
        if needle in low:
            return bucket
    if "http " in low or "search failed" in low or "timeout" in low:
        return "upstream_error"
    return "tool_error"


def init_schema(connection=None) -> None:
    sql = """
        CREATE TABLE IF NOT EXISTS tool_failures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            user_id INTEGER,
            thread_id INTEGER,
            run_id TEXT NOT NULL DEFAULT '',
            model TEXT NOT NULL DEFAULT '',
            source_type TEXT NOT NULL DEFAULT '',
            upstream_model TEXT NOT NULL DEFAULT '',
            round_index INTEGER,
            phase TEXT NOT NULL DEFAULT '',
            tool_name TEXT NOT NULL DEFAULT '',
            call_id TEXT NOT NULL DEFAULT '',
            arguments TEXT NOT NULL DEFAULT '',
            error_kind TEXT NOT NULL DEFAULT 'tool_error',
            error TEXT NOT NULL DEFAULT '',
            trace TEXT NOT NULL DEFAULT '',
            exception TEXT NOT NULL DEFAULT '',
            latency_ms INTEGER,
            reasoning TEXT NOT NULL DEFAULT '',
            user_text TEXT NOT NULL DEFAULT ''
        )
    """
    indexes = (
        "CREATE INDEX IF NOT EXISTS tool_failures_created ON tool_failures (created_at)",
        "CREATE INDEX IF NOT EXISTS tool_failures_kind ON tool_failures (error_kind, created_at)",
        "CREATE INDEX IF NOT EXISTS tool_failures_tool ON tool_failures (tool_name, created_at)",
        "CREATE INDEX IF NOT EXISTS tool_failures_model ON tool_failures (model, created_at)",
    )
    if connection is not None:
        connection.execute(sql)
        for item in indexes:
            connection.execute(item)
        return
    with db.tx() as conn:
        conn.execute(sql)
        for item in indexes:
            conn.execute(item)


def record(
    *,
    tool_name: str,
    error: str = "",
    kind: str = "",
    arguments: str = "",
    call_id: str = "",
    user_id: int | None = None,
    thread_id: int | None = None,
    run_id: str = "",
    model: str = "",
    source_type: str = "",
    upstream_model: str = "",
    round_index: int | None = None,
    phase: str = "",
    latency_ms: int | None = None,
    trace: dict | None = None,
    exception: str = "",
    reasoning: str = "",
    user_text: str = "",
) -> int | None:
    """Best-effort insert. Never raises."""
    try:
        try:
            trace_json = json.dumps(trace or {}, ensure_ascii=False, default=str)
            if len(trace_json) > TRACE_MAX:
                # Keep a JSON envelope rather than an unparsable sliced object.
                original_chars = len(trace_json)
                trace_json = json.dumps({
                    "truncated": True,
                    "original_chars": original_chars,
                    "preview": trace_json[:1000],
                    **{key: _clip((trace or {}).get(key), 400) for key in ("name", "status", "kind", "error")},
                }, ensure_ascii=False)
        except (TypeError, ValueError):
            trace_json = ""
        trace_json = scrub(trace_json)
        row = (
            db.now(),
            int(user_id) if user_id is not None else None,
            int(thread_id) if thread_id is not None else None,
            _clip(run_id, 128),
            _clip(model, 200),
            _clip(source_type, 32),
            _clip(upstream_model, 200),
            int(round_index) if round_index is not None else None,
            _clip(phase, 16),
            _clip(tool_name, 64) or "unknown",
            _clip(call_id, 128),
            scrub(_clip(arguments, ARGUMENTS_MAX)),
            classify(error, kind=kind, name=tool_name),
            scrub(_clip(error, ERROR_MAX)),
            trace_json,
            # A traceback's last lines name the exception; keep those.
            scrub(str(exception or "")[-EXCEPTION_MAX:]),
            int(latency_ms) if latency_ms is not None else None,
            scrub(_clip(reasoning, REASONING_MAX)),
            scrub(_clip(user_text, USER_TEXT_MAX)),
        )
        with db.tx() as conn:
            cur = conn.execute(
                """INSERT INTO tool_failures (
                    created_at, user_id, thread_id, run_id, model, source_type, upstream_model,
                    round_index, phase, tool_name, call_id, arguments, error_kind, error,
                    trace, exception, latency_ms, reasoning, user_text
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                row,
            )
            new_id = cur.lastrowid
            if new_id and new_id % PRUNE_EVERY == 0:
                conn.execute(
                    "DELETE FROM tool_failures WHERE id <= "
                    "(SELECT id FROM tool_failures ORDER BY id DESC LIMIT 1 OFFSET ?)",
                    (RETENTION_ROWS,),
                )
                conn.execute("DELETE FROM tool_failures WHERE created_at < ?", (_hours_ago(RETENTION_DAYS * 24),))
        return new_id
    except Exception:
        logger.debug("tool failure log skipped", exc_info=True)
        return None


def _row_view(row) -> dict:
    out = dict(row)
    raw = out.get("trace")
    if isinstance(raw, str) and raw:
        try:
            out["trace"] = json.loads(raw)
        except (json.JSONDecodeError, ValueError):
            pass
    return out


def recent(
    *,
    limit: int = 200,
    offset: int = 0,
    kind: str = "",
    tool: str = "",
    model: str = "",
    user_id: int | None = None,
) -> list[dict]:
    limit = max(1, min(int(limit), 500))
    offset = max(0, int(offset))
    clauses = []
    args: list = []
    if kind:
        clauses.append("error_kind=?")
        args.append(kind)
    if tool:
        clauses.append("tool_name=?")
        args.append(tool)
    if model:
        clauses.append("model=?")
        args.append(model)
    if user_id is not None:
        clauses.append("user_id=?")
        args.append(int(user_id))
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    args.extend([limit, offset])
    rows = db.fetchall(
        f"SELECT * FROM tool_failures {where} ORDER BY id DESC LIMIT ? OFFSET ?",
        tuple(args),
    )
    return [_row_view(row) for row in rows]


def summary(*, hours: int = 168) -> dict:
    hours = max(1, min(int(hours), 24 * 365))
    window = _hours_ago(hours)
    out: dict = {"hours": hours, "total": 0, "by_kind": {}, "by_tool": {}, "by_model": {}}
    row = db.fetchone("SELECT COUNT(*) AS n FROM tool_failures WHERE created_at >= ?", (window,))
    out["total"] = int(row["n"]) if row else 0
    for key, column in (("by_kind", "error_kind"), ("by_tool", "tool_name"), ("by_model", "model")):
        rows = db.fetchall(
            f"SELECT {column} AS k, COUNT(*) AS n FROM tool_failures "
            f"WHERE created_at >= ? GROUP BY {column} ORDER BY n DESC LIMIT 50",
            (window,),
        )
        out[key] = {str(r["k"] or "unknown"): int(r["n"]) for r in rows}
    return out


def fingerprints(*, hours: int = 168, limit: int = 40) -> list[dict]:
    """Distinct (tool, kind, error) clusters so common failures surface once."""
    hours = max(1, min(int(hours), 24 * 365))
    window = _hours_ago(hours)
    limit = max(1, min(int(limit), 200))
    rows = db.fetchall(
        """SELECT tool_name, error_kind, substr(error, 1, 160) AS error, COUNT(*) AS n,
                  MIN(created_at) AS first_seen, MAX(created_at) AS last_seen,
                  COUNT(DISTINCT model) AS models
           FROM tool_failures WHERE created_at >= ?
           GROUP BY tool_name, error_kind, substr(error, 1, 160)
           ORDER BY n DESC LIMIT ?""",
        (window, limit),
    )
    return [dict(r) for r in rows]


GUIDE = (
    "Failed tool-call log for the Fuse dashboard chat loop. Each failure is one row: "
    "tool_name is the tool the model called; arguments are the JSON arguments it sent "
    "(artifact HTML redacted); error is what the model was told; error_kind is the "
    "root-cause bucket. Reading the buckets: internal_exception = bug in Fuse itself; "
    "malformed_call / unknown_tool / invalid_arguments / no_valid_query / over_call_cap = "
    "model behavior problems (fixable with prompting or schema changes); "
    "tool_not_loaded / refused = coding-catalog usage mistakes; not_allowed = the model "
    "used a URL it was not given, a private address, or a path outside the project; "
    "permission_denied = the user, Jev (Auto mode) or an unattended run refused access to a "
    "location (frequent denials of the same path mean the model keeps reaching outside its grant); "
    "budget_exhausted / rate_limited = Fuse-side limits the model ran into; "
    "upstream_error = environment or provider problems, not the model "
    "(agent timed out / agent is busy are upstream_error); not_found = a path, job, subagent or host alias that "
    "does not exist (No such file or directory, an unknown host alias: most often the model guessed it); "
    "interrupted = client cancelled; vault_locked / unavailable = context problems "
    "(agent is offline is unavailable). run_code rows: code_error = the snippet threw (its own bug or a failed "
    "call it did not catch); command_failed = a command it ran through sh exited non-zero, which is the command's "
    "outcome, not a fault in the code; timeout / memory / cpu = the snippet ran past its deadline, heap or CPU limit "
    "(the model's code did too much or looped); worker / busy = the code runner stopped or had no free slot (Fuse "
    "or server load, not the model). A row with phase 'code' is a call a run_code snippet made (call_id is the "
    "run_code call's); the snippet's own failure is a run_code row. Workspace grep/list errors should include the "
    "connector stderr and exit code, not a bare 'exit'. reasoning holds the model's reasoning right before "
    "the failed call; user_text is the user request that started the turn; model and "
    "upstream_model identify the route. For unknown_tool rows, trace.suggestion (when present) "
    "is the real tool Fuse proposed back to the model, and error contains the exact corrective "
    "reply — repeated failures where suggestion is set mean the model ignored the correction. "
    "Group by fingerprint to find common failures. rates counts every call, successes too "
    "(app/tool_stats.py, no content): by_tool, by_model, by_family (the model without its route), by_mode (chat, "
    "coding, code_only), by_agent (main, sub, auto, assistant), by_os (the host's, for host tools), by_source and "
    "by_phase ('direct', 'code' = calls run_code "
    "snippets made, 'code_bg' = calls made after a snippet moved to the background) with failure_rate = "
    "error / (ok + error + exit) and exit_rate = exit / the same (exit: a command that ran and exited non-zero, "
    "kind its exit code's bucket, 127 = command not found); refused = helper calls run_code refused before they "
    "ran (kind: unknown_helper, bad_args, args_too_big, ...); not_run = held back after an earlier failure; "
    "jobs = how background commands, monitors and subagents ended; by_tool_model = each tool's rates per model; issues = the "
    "commonest non-ok outcomes with a scrubbed signature (an error's first line without quoted text, paths, numbers "
    "or ids; for exits and sh failures the program), first and last hour, likely_cause (fuse, model, command, "
    "environment, limit, user or cascade: who most likely has to act, by kind; a heuristic), per model its count, "
    "that model's calls of the tool and the rate, and spread (all_models: every model that used the tool hit it, "
    "so suspect Fuse, the tool or the shared prompt; some_models: those models or how they are prompted; "
    "one_model_used_it: no comparison yet), repeats (failures the same run had already hit: the model did not act on "
    "the error; high repeats on unknown_tool or not_in_mode point at a prompt that names a tool it should not), and "
    "its split by mode and os; moved = calls that went on in the background (their end is a code_bg or job row); "
    "call_failed = run_code threw because a call failed and the code did not catch it (the call's own row has the "
    "cause); not_in_mode = a code-only agent called a file or shell tool directly; truncated_call = the reply was cut "
    "off inside a call; judge_denied = the Auto-mode judge refused it (likely_cause policy); deploys = when each release started running, to compare before and "
    "after a fix; notes = what run_code counted beside calls (promise_text = a "
    "call's result used without await, calls_stopped = calls not awaited, helper_shadowed, no_value, value_cut, "
    "calls_1 / calls_2_4 / calls_5p = tool calls a run made, reuse = it read a name an earlier run left, "
    "long_literal = a long path written out three times, read_fallback = a read a line read refused, answered from the file's bytes, ref_plain / ref_template = an undefined name it took for "
    "held, or a shell ${x} in a backtick string, "
    "kernel_restart, detached, ...) and tips.* = the harness tips models needed (wrap = run_code passing one "
    "call through, page = run_code steps with no call, ack = lone steps whose result was not needed, code = "
    "single direct calls that a snippet should batch)."
)


def analysis_pack(
    *,
    limit: int = 200,
    hours: int = 168,
    kind: str = "",
    tool: str = "",
    model: str = "",
) -> dict:
    from . import tool_stats

    return {
        "guide": GUIDE,
        "generated_at": db.now(),
        "summary": summary(hours=hours),
        "rates": tool_stats.summary(hours=hours),
        "fingerprints": fingerprints(hours=hours),
        "recent": recent(limit=limit, kind=kind, tool=tool, model=model),
    }
