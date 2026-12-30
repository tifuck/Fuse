"""Executing one tool round: call caps, same-step ordering domains,
concurrent workers, per-job validation/execution/trace shaping and
best-effort failure logging.

run_tools takes its executor as a narrow explicit parameter; the
app.chat_runtime wrapper injects `execute_tool` at call time so
`patch("app.chat_runtime.execute_tool")` keeps intercepting calls."""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextlib
import itertools
import json
import logging
import re
import time
import traceback
from types import SimpleNamespace

from fastapi import Request

from .. import chats, code_mode, command_jobs, injection_probe, tool_stats
from ..chat_tools import ARTIFACT_TOOL_IDS, HISTORY_TOOL_IDS
from ..code_worker import CHECKPOINTED

from .parsing import _ARG_LIMIT_FILE, _ARG_OVERFLOW
from .stream import _SENTINEL, HEARTBEAT_S
from .tool_jobs import (CODE_RESULT_CHARS, MAX_TOOL_CALLS, ToolJob, _child_summary_args, _keep_calls_tail,
                        _redact_tool_args, _running_event, jobs_from_calls)

logger = logging.getLogger(__name__)


class CheckpointFailed(ValueError):
    """The run's transcript could not be saved even after retries. A
    ValueError so chat_runs shows its message instead of a generic failure."""


MAX_CALLS_PER_ROUND = 32


FETCH_CONCURRENCY = 4


# Tools whose results get a compact [duration Nms] line when they run slow.
# Shell-family tools already embed timing in their result envelope.
_DURATION_SUFFIX_TOOLS = frozenset(
    {
        "read_file",
        "list_dir",
        "grep",
        "glob",
        "write_file",
        "search_replace",
        "copy_file",
        "web_search",
        "fetch_url",
        "load_skill",
        "search_tools",
        "search_models",
        "read_transcript",
    }
)


# Same-step ordering domains (see _run_tools.worker). run_code names no host
# (""), so it orders against every host's calls; copy_file reads one host and
# writes others, so it does too (_ALL_HOSTS).
_HOST_MUTATING_TOOLS = frozenset(
    {"write_file", "search_replace", "run_terminal_command", "monitor", "kill_command", "run_code", "copy_file"}
)
_ALL_HOSTS = frozenset({"run_code", "copy_file"})
_HOST_READ_TOOLS = frozenset({"read_file", "list_dir", "grep", "glob"})
# Read-only helpers capped at _CHILD_READ_ROWS UI rows inside one run_code call so a
# 500-call scan does not flood SSE or bloat the saved thread trace.
_CHILD_ROW_CAPPED = _HOST_READ_TOOLS | frozenset(HISTORY_TOOL_IDS) | frozenset(
    {"search_tools", "search_models", "list_subagents", "recall"}
)
# Reads run_code made: each shows this much on its row (the code got the
# whole text), and only the first of them in a run get a row at all, so a
# run of hundreds of reads cannot fill the message's trace list.
_CHILD_READ_OUTPUT_MAX = 1_000
_CHILD_READ_ROWS = 40
# Raw file text, higher search ceilings and structured catalog/memory/history results for the code to filter.
_RAW_FOR_CODE = frozenset({"read_file", "grep", "glob", "search_tools", "recall", "read_chat"})


def _host_key(arguments: str) -> str:
    """The host alias a call names, lowercased; "" when omitted (the bound host)."""
    try:
        host = json.loads(arguments or "{}").get("host")
    except (ValueError, AttributeError, RecursionError):
        return ""
    return host.strip().lower() if isinstance(host, str) else ""


def _host_meta_rows(user_id: int, bound_host_id) -> tuple[dict, dict, str]:
    """One user_hosts query per round, returning (os_by_alias, shells_by_alias, bound_alias)."""
    from .. import db

    oses, shells, bound = {}, {}, ""
    try:
        for row in db.fetchall("SELECT id, alias, agent_os FROM user_hosts WHERE user_id=?", (int(user_id),)):
            alias = str(row["alias"] or "").strip().lower()
            os_name = tool_stats.os_name(row["agent_os"])
            shell_kind = "powershell" if os_name == "windows" else "bash"
            oses[alias] = os_name
            shells[alias] = shell_kind
            if bound_host_id and int(row["id"]) == int(bound_host_id):
                oses[""] = os_name
                shells[""] = shell_kind
                bound = alias
    except Exception:
        logger.debug("host metadata lookup failed", exc_info=True)
    return oses, shells, bound


def _host_oses(user_id: int, bound_host_id) -> dict:
    """Each of the user's hosts' OS by alias, and the bound one's as "", for the counts (app/tool_stats.py)."""
    return _host_meta_rows(user_id, bound_host_id)[0]


def _same_host(a: str, b: str) -> bool:
    # An omitted host is the bound host, which may also be named explicitly.
    return not a or not b or a == b


def _bound_alias(user_id: int, host_id) -> str:
    """The bound host's alias, lowercased; "" when there is none."""
    from .. import hosts

    try:
        row = hosts.host_row(user_id, int(host_id)) if host_id else None
    except Exception:
        logger.debug("bound host lookup failed", exc_info=True)
        row = None
    return str(row["alias"] or "").strip().lower() if row else ""


def _read_counts(name: str, output: str) -> dict:
    """What a read found, counted on its whole output as the views count its
    stored text (console tool-formatting.js consoleLineCount and
    consoleMatchCount): for a read whose stored text is cut."""
    rows = [line.strip() for line in re.sub(r"^From host [^\n]*:\n", "", output).split("\n")]
    rows = [line for line in rows if line]
    while rows and re.fullmatch(r"\(.*\)", rows[-1]):
        rows.pop()
    if name in ("read_file", "list_dir"):
        return {"output_lines": len(rows)}
    rows = [line for line in rows if line != "--"]
    return {"match_count": sum(bool(re.search(r":\d+:", line)) for line in rows) or len(rows)}


def _gate_failure(job: ToolJob, jobs: list[ToolJob] = ()) -> str:
    """How an earlier host-changing call of the step failed, as the skip text
    words it; "" when a later call on its host may still run. Asked only
    while the user has not stopped the round, so an interrupt is a failure.
    A run_code counts only once one of its own host-changing calls (in jobs,
    the round's) started: a read-only snippet that threw, or a run that never
    ran, changed nothing."""
    status, code = job.trace.get("status"), job.trace.get("exit_code")
    if job.name == "run_code" and job.trace.get("background"):
        try:
            asked = json.loads(job.arguments or "{}").get("background") is True
        except (ValueError, AttributeError, RecursionError):
            asked = False
        # Moved there at its deadline, it may still change any host; started there, it was meant to run alongside.
        return "" if asked else "moved to the background and has not finished"
    if job.name == "run_code" and not any(
            j.parent == job.event_id and j.name in code_mode.MUTATING and j.started for j in jobs):
        return ""
    if status == "error":
        return "failed"
    if status == "interrupted":
        return "was interrupted"
    if job.name != "run_terminal_command":
        return ""
    if type(code) is int and code != 0:
        return f"exited {code}"
    from ..workspace_ops.common import _as_bool

    try:
        # Parsed as the tool parses it, so a call it started in the background is one here too.
        background = _as_bool(json.loads(job.arguments or "{}").get("background"))
    except (ValueError, AttributeError, RecursionError):
        background = False
    # A foreground command moved to the background has not finished yet.
    return "moved to the background and has not finished" if status == "running" and not background else ""


def _split_host_lists(jobs: list[ToolJob], user_id: int) -> list[ToolJob]:
    """One job per host for a run_terminal_command host list, so ordering,
    permissions, command jobs and transcript rows stay per host. The jobs
    share the call id and keep the call as sent; _tool_messages merges them
    back into one result. An invalid list stays whole and the executor
    reports why."""
    from ..workspace import WorkspaceError, host_list

    out = []
    for job in jobs:
        try:
            args = json.loads(job.arguments or "{}") if job.name == "run_terminal_command" else None
            aliases = host_list(user_id, args["host"]) if isinstance(args, dict) and isinstance(args.get("host"), list) else []
        except (ValueError, RecursionError, WorkspaceError):
            aliases = []
        if not aliases:
            out.append(job)
            continue
        for k, alias in enumerate(aliases):
            out.append(ToolJob(
                orig_index=job.orig_index,
                call_id=job.call_id,
                name=job.name,
                arguments=json.dumps({**args, "host": alias}, ensure_ascii=False),
                event_id=job.event_id if len(aliases) == 1 else f"{job.event_id}_{k}",
                call_arguments=job.arguments,
            ))
    return out


async def _record_failure(
    *,
    job: ToolJob | None,
    trace: dict | None,
    diag: dict,
    user_id: int | None,
    thread_id: int | None,
    phase: str = "",
    latency_ms: int | None = None,
    exception: str = "",
    name: str = "",
    arguments: str = "",
    call_id: str = "",
    kind: str = "",
    error: str = "",
) -> None:
    """Log one failed tool call. Best effort; must never break the stream."""
    try:
        from .. import tool_failures

        trace = trace or {}
        if job is not None:
            if job.probe and job.name == "read_file" and tool_stats.probe_miss(trace):
                return
            name = name or job.name
            arguments = arguments if arguments else job.arguments
            call_id = call_id or job.call_id
        if name in ARTIFACT_TOOL_IDS or name == "remember" or not name:
            arguments = _redact_tool_args(name, arguments)
        logged = {
            "error": error or str(trace.get("error") or ""),
            "arguments": arguments,
            "trace": trace,
            "exception": exception or str(trace.get("exception") or ""),
            "reasoning": str(diag.get("reasoning") or ""),
            "user_text": str(diag.get("user_text") or ""),
        }
        from .. import secret_guard

        # Every admin reads this log: protected values go in as stand-ins.
        logged = await asyncio.to_thread(lambda: secret_guard.mask_value(secret_guard.map_for(user_id), logged))
        await asyncio.to_thread(
            tool_failures.record,
            tool_name=name or "unknown",
            error=logged["error"],
            kind=kind or str(trace.get("kind") or ""),
            arguments=logged["arguments"],
            call_id=call_id,
            user_id=user_id,
            thread_id=thread_id,
            run_id=str(diag.get("run_id") or ""),
            model=str(diag.get("model") or ""),
            source_type=str(diag.get("source_type") or ""),
            upstream_model=str(diag.get("upstream_model") or ""),
            round_index=diag.get("round"),
            phase=phase,
            latency_ms=latency_ms if latency_ms is not None else trace.get("latency_ms"),
            trace=logged["trace"],
            exception=logged["exception"],
            reasoning=logged["reasoning"],
            user_text=logged["user_text"],
        )
    except Exception:
        logger.debug("tool failure log skipped", exc_info=True)


async def run_tools(
    calls: list[dict],
    *,
    user_id: int,
    allowed_urls: set[str],
    request: Request,
    completion_i: int,
    budgets: dict,
    thread_id: int | None = None,
    bound_host_id: int | None = None,
    bound_cwd: str = "",
    coding: bool = False,
    loaded: list[str] | None = None,
    parent_run_id: str | None = None,
    user=None,
    session: dict | None = None,
    persist=None,
    diag: dict | None = None,
    execute_tool,
):
    session = session or {
        "coding": coding,
        "project_session": False,
        "bound_host_id": bound_host_id,
        "bound_cwd": bound_cwd,
    }
    # Every path in a model step was written against the same working folder.
    # A first write may bind the next step, never rebase its own batch or snippet.
    bound_host_id = session.get("bound_host_id")
    bound_cwd = session.get("bound_cwd") or ""
    diag = diag or {}
    stats = tool_stats.context(diag, session, coding=coding)
    host_meta: tuple[dict, dict, str] | None = None

    async def load_host_meta() -> tuple[dict, dict, str]:
        nonlocal host_meta
        if host_meta is None:
            host_meta = await asyncio.to_thread(_host_meta_rows, user_id, bound_host_id)
        return host_meta

    async def stats_os(job: ToolJob) -> str:
        """The OS of the host a host tool's call ran on; "" for other tools."""
        if job.name == "run_code" or job.name not in _HOST_READ_TOOLS | _HOST_MUTATING_TOOLS:
            return ""
        oses, _, _ = await load_host_meta()
        return oses.get(_host_key(job.arguments), "")
    jobs = jobs_from_calls(calls, completion_i)
    code_only = bool(session.get("code_only"))
    helpers = session.get("code_helpers")
    if not code_only:
        jobs = await asyncio.to_thread(_split_host_lists, jobs, user_id)
    queue: asyncio.Queue = asyncio.Queue()
    cancel = asyncio.Event()
    persist_lock = asyncio.Lock()
    # run_code's calls: event_id -> the run_code row's event_id; the reads
    # past _CHILD_READ_ROWS draw no row (unshown).
    parents: dict[str, str] = {}
    parent_scopes: dict[str, str] = {}
    child_counts: dict[str, int] = {}
    child_reads: dict[str, int] = {}
    unshown: set[str] = set()
    # Permission prompts waiting for the user: run_code's deadline stops for them.
    asking: set[str] = set()

    def emit(obj) -> None:
        if isinstance(obj, dict) and obj.get("event") == "permission" and obj.get("kind") == "tool_permission":
            (asking.add if obj.get("status") == "pending" else asking.discard)(str(obj.get("id") or ""))
        if isinstance(obj, dict) and obj.get("event") == "tool" and obj.get("id") in parents:
            if obj["id"] in unshown:
                return
            obj = {**obj, "parent": parents[obj["id"]]}
        queue.put_nowait(obj)

    from .. import permissions as permissions_mod

    perm_gate = permissions_mod.Gate(
        user_id=user_id,
        thread_id=thread_id,
        run_id=str((session or {}).get("run_id") or ""),
        requester=(session or {}).get("requester") or {"role": "main"},
        unattended=bool((session or {}).get("unattended")),
        notify=emit,
        cancel=cancel,
    )

    async def dispatch(job: ToolJob, gate, **kwargs):
        # A REPL can outlive this turn's tool set. Check every call here,
        # including calls made after a background handoff.
        if job.parent and helpers is not None and job.name not in helpers:
            text = f"{job.name} is not available to this agent in this session."
            return text, {"name": job.name, "status": "error", "kind": "denied", "error": text}
        return await execute_tool(
            job.name, job.arguments, user_id=user_id, allowed_urls=allowed_urls, budgets=budgets,
            thread_id=thread_id, bound_host_id=bound_host_id, bound_cwd=bound_cwd,
            loaded=loaded, parent_run_id=parent_run_id, user=user, session=session,
            enabled=session.get("enabled_tools"), gate=gate,
            **({"raw": True} if job.parent and job.name in _RAW_FOR_CODE else {}), **kwargs,
        )

    async def persist_now() -> None:
        if persist is None:
            return
        async with persist_lock:
            with command_jobs.checkpoint_receipts(jobs):
                result = persist(jobs)
                if hasattr(result, "__await__"):
                    await result

    async def heartbeat():
        while not cancel.is_set():
            try:
                await asyncio.wait_for(cancel.wait(), timeout=HEARTBEAT_S)
            except asyncio.TimeoutError:
                emit({"event": "heartbeat"})

    async def run_job(job: ToolJob, phase: str):
        started, os_ = time.monotonic(), await stats_os(job)
        tool_truncated: bool | None = None
        try:
            tool_truncated = await _run_job(job, phase)
        finally:
            if job.done:
                tool_stats.record(job.name, job.trace, phase="code" if job.parent else "", os=os_, **stats,
                                  latency_ms=int((time.monotonic() - started) * 1000), in_chars=len(job.arguments or ""),
                                  truncated=tool_truncated, probe=job.probe)

    async def _run_job(job: ToolJob, phase: str):
        started = time.monotonic()
        job.started = not cancel.is_set()
        if cancel.is_set():
            job.text = "Tool interrupted."
            job.trace = {"name": job.name, "status": "interrupted", "kind": "interrupted", "id": job.event_id}
            job.done = True
            await _record_failure(
                job=job,
                trace=job.trace,
                diag=diag,
                user_id=user_id,
                thread_id=thread_id,
                phase=phase,
            )
            await persist_now()
            emit({"event": "tool", **job.trace})
            return
        running = _running_event(job)
        emit(running)
        if job.name == "run_code":
            # Kept on the row whether the run finishes, stops or fails.
            job.trace = {k: running[k] for k in ("description", "code") if k in running}
        # Save before each effect, even when it changes no host: a resume
        # must know the call might have happened.
        checkpoint = not job.parent or job.name in CHECKPOINTED
        if checkpoint:
            await persist_now()
        raw_args = (job.arguments or "").strip()
        if raw_args:
            try:
                if len(raw_args) > _ARG_LIMIT_FILE or not isinstance(json.loads(raw_args), dict):
                    raise ValueError("arguments must be a bounded JSON object")
            except (json.JSONDecodeError, ValueError, RecursionError):
                # Truncated/invalid arguments used to fall through to the tool
                # as an empty dict, so e.g. get_subagent_output ran with no id
                # and the model kept retrying mid-JSON fragments forever.
                # Refuse execution and hand the model a corrective signal.
                oversized = raw_args == _ARG_OVERFLOW or len(raw_args) > _ARG_LIMIT_FILE
                if oversized and job.name == "spawn_subagent":
                    job.text = "[Fuse] Arguments too large; nothing sent. " + code_mode.spawn_size_hint()
                elif oversized and job.name == "run_code":
                    job.text = (f"[Fuse] Snippet NOT executed: arguments exceeded {_ARG_LIMIT_FILE:,} JSON characters. "
                                "Shorten the snippet or split it across runs.")
                    if helpers and "write_file" in helpers:
                        job.text += " Send large file text via write_file or search_replace outside run_code."
                    if session.get("allow_spawn"):
                        job.text += " For delegation, " + code_mode.spawn_size_hint()
                elif oversized:
                    split = (
                        "publish a smaller page, then grow it with edit_artifact calls"
                        if job.name in ARTIFACT_TOOL_IDS
                        else "write the file in parts"
                    )
                    job.text = (
                        "[Fuse] This tool call was NOT executed: its arguments exceeded the "
                        f"{_ARG_LIMIT_FILE}-character limit. Do not re-send it unchanged; split the "
                        f"work into smaller calls (for example, {split})."
                    )
                else:
                    job.text = (
                        "[Fuse] This tool call was NOT executed: its JSON arguments were truncated "
                        "or invalid. Re-issue the complete tool call with the full arguments object."
                    )
                job.trace = {
                    "name": job.name,
                    "status": "error",
                    "kind": "invalid_arguments",
                    "error": job.text,
                    "id": job.event_id,
                }
                job.done = True
                await _record_failure(
                    job=job,
                    trace=job.trace,
                    diag=diag,
                    user_id=user_id,
                    thread_id=thread_id,
                    phase=phase,
                    kind="invalid_arguments",
                    error="tool call arguments were not valid JSON",
                )
                await persist_now()
                emit({"event": "tool", **job.trace})
                return
        arguments = job.arguments
        try:

            def on_progress(qr):
                emit(
                    {
                        "event": "tool",
                        "id": job.event_id,
                        "status": "progress",
                        "query": qr.query,
                        "n": len(qr.hits),
                        "latency_ms": qr.latency_ms,
                    }
                )

            launch_save = None

            def on_started(trace):
                nonlocal launch_save
                clean = {k: v for k, v in trace.items() if k != "_fuse_stderr"}
                job.trace = {**job.trace, **clean, "id": job.event_id}
                emit({"event": "tool", **clean, "id": job.event_id})
                # A command or subagent can outlive a restart during its
                # foreground wait. Save its issued id, not just the intent.
                if job.parent and checkpoint and trace.get("child_id") and launch_save is None and persist is not None:
                    launch_save = asyncio.create_task(persist_now())

            def on_output(fields):
                emit({"event": "tool", "status": "progress", **fields, "id": job.event_id})

            run_coding = bool(session.get("coding")) if session else coding
            if job.name == "run_code" and not job.parent and session and session.get("code_mode") is False:
                # The chat switched code mode off: the schema is gone, but a model may still call it.
                text = ("run_code is unavailable: stop and tell the user." if code_only else
                        "run_code is off in this chat: call the tools directly.")
                trace = {"name": "run_code", "status": "error", "kind": "unavailable", "error": text}
            elif job.name == "run_code" and not job.parent and run_coding:
                # The chat's REPL; a subagent shares its parent's thread, so it gets one of its own
                # (one with no run id gets a REPL for this call alone, never the main agent's).
                agent_run = str(session.get("run_id") or "")
                subagent = (session.get("requester") or {}).get("role") == "subagent"
                kernel = None if not thread_id or (subagent and not agent_run) else (
                    user_id, thread_id, f"agent:{agent_run}" if subagent else "")
                scope = code_mode.taint_scope(kernel) or job.event_id
                parent_scopes[job.event_id] = scope
                _, shells_map, bound_alias = await load_host_meta()
                text, trace = await code_mode.run(
                    arguments, call=lambda name, args, probe=False: run_child(job, name, args, probe),
                    paused=lambda: bool(asking),
                    owner=(user_id, thread_id), kernel=kernel,
                    background=code_background(job, run_coding, scope) if thread_id else None,
                    shells=shells_map,
                    detach_s=code_mode.UNATTENDED_DETACH_S if session and session.get("unattended") else None,
                    bound=bound_alias,
                    # Code-only stays code-only when run_code cannot run: the agent retries it or tells the user.
                    only=code_only,
                    model=stats["model"], stats=stats,
                )
            else:
                # All helpers in this REPL share the secret-read taint scope.
                gate = perm_gate.scoped(parent_scopes.get(job.parent, job.parent)) if job.parent else perm_gate
                try:
                    with command_jobs.defer_inline_receipts(job if persist is not None else None):
                        text, trace = await dispatch(
                            job, gate, coding=run_coding, cancel=cancel, http_request=request,
                            on_query_done=on_progress if job.name == "web_search" else None,
                            on_started=on_started, on_output=on_output,
                        )
                finally:
                    if launch_save is not None:
                        await launch_save
            latency_ms = int((time.monotonic() - started) * 1000)
            trace = dict(trace)
            job.loaded_skills = trace.pop("_fuse_loaded_skills", [])
            fuse_stderr = trace.pop("_fuse_stderr", None)
            if fuse_stderr is not None:
                job._fuse_stderr = fuse_stderr
            fuse_masked = bool(trace.pop("_fuse_masked", False))
            if fuse_masked:
                job._fuse_masked = True
            image = trace.pop("image", None)
            if job.name == "read_file" and isinstance(image, dict) and not job.probe and trace.get("status") not in ("error", "interrupted"):
                data = image.get("data")
                if (image.get("mime") in ("image/png", "image/jpeg", "image/webp")
                        and isinstance(data, str) and 0 < len(data) <= 4 * ((5 * 1024 * 1024 + 2) // 3)):
                    try:
                        decoded = base64.b64decode(data, validate=True)
                        if 0 < len(decoded) <= 5 * 1024 * 1024:
                            job.image = image
                    except (ValueError, binascii.Error):
                        pass
                if job.image:
                    trace["image"] = chats.tool_image_metadata(image)
                    run_id = str(session.get("run_id") or "")
                    if re.fullmatch(r"[A-Za-z0-9_-]{1,80}", run_id):
                        trace["image"]["preview_url"] = f"/chat/runs/{run_id}/images/{job.event_id}"
                else:
                    text = (text or "") + "\n[Image unavailable: invalid or oversized normalized image payload; no pixels delivered.]"
            if job.name in ("get_command_output", "kill_command") and (not job.parent or trace.get("status") != "error"):
                args = json.loads(raw_args or "{}")
                trace.setdefault("child_id", str(args.get("id") or args.get("child_id") or ""))
            try:
                if job.name in ("run_terminal_command", "get_command_output", "kill_command", "monitor") and trace.get("child_id"):
                    from .. import chat_store as store
                    trace["job_id"] = trace["child_id"]
                    if thread_id:
                        def _command_row(child_id):
                            with store.db.tx() as conn:
                                return store.command_rows(conn, user_id, thread_id, [child_id]).get(child_id)

                        row = await asyncio.to_thread(_command_row, trace["child_id"])
                        if row and not (job.name == "get_command_output" and trace.get("status") == "running"
                                        and row["status"] not in ("running", "cancelling")):
                            stored_trace = store.command_trace(row, job.name)
                            if job.name == "kill_command":
                                # The receipt says what this call found; the job may have ended since.
                                stored_trace = {key: stored_trace[key] for key in ("command_id", "command", "description", "host", "cwd")
                                                if key in stored_trace}
                            elif row["status"] in ("running", "cancelling") and trace.get("status") != "running":
                                # The command ended before its row's final write: the row's live state is stale.
                                for key in ("state", "execution_status", "elapsed_ms"):
                                    stored_trace.pop(key, None)
                            trace = ({**stored_trace, **trace} if job.name == "kill_command" or row["status"] in ("running", "cancelling")
                                     else {**trace, **stored_trace})
                if job.name == "kill_command":
                    from .. import chat_store as store
                    store.settle_kill_receipt(trace)
            except Exception:
                # The tool already ran: a bookkeeping failure must not replace
                # its result with "Tool failed." (the model would re-run a
                # command that succeeded).
                logger.exception("Post-tool bookkeeping failed for %s", job.name)
            if trace.get("status") == "running" and job.name in ("get_command_output", "get_subagent_output"):
                trace.update(status="done", execution_status="running", background=True)
            # Capture the tool's own truncation before UI row clipping (especially 1 KB child-read rows).
            tool_truncated = bool(trace.get("truncated"))
            output = trace.get("output") if isinstance(trace.get("output"), str) else (text or "")
            if job.event_id in unshown:
                trace["output"] = ""
            else:
                keep = _CHILD_READ_OUTPUT_MAX if job.parent and job.name in _HOST_READ_TOOLS else chats.TOOL_OUTPUT_MAX
                trace["output"] = output[-keep:] if trace.get("output_mode") == "tail" else output[:keep]
            if job.name == "run_code" and not job.parent:
                # The views count its calls from its closing lines.
                trace["output"] = _keep_calls_tail(output, keep)
            if job.name in _HOST_READ_TOOLS and len(output) > len(trace["output"]):
                # The row says how much it read, not how much of it was kept.
                trace.update(_read_counts(job.name, output))
            trace["output_retained_chars"] = len(trace["output"])
            if trace.get("output_mode") == "tail" and trace.get("output_start") is not None:
                trace["output_start"] += len(output) - len(trace["output"])
            trace["output_chars"] = max(len(output), int(trace.get("output_chars") or 0))
            trace["truncated"] = bool(trace.get("truncated") or trace["output_chars"] > len(trace["output"]))
            # Every executed tool reports its wall-clock duration; shell jobs
            # carry timing inside their result envelope already.
            if latency_ms >= 1000 and job.name in _DURATION_SUFFIX_TOOLS and not job.parent:
                text = f"{text or ''}\n[duration {latency_ms}ms]" if (text or "").strip() else (text or "")
            if not job.parent:
                text = injection_probe.annotate(text or "")
            job.text, job.trace = text, {**job.trace, **trace, "id": job.event_id,
                                      "duration_ms": trace.get("duration_ms", latency_ms), "call_duration_ms": latency_ms}
            if job.name == "run_code" and not job.parent:
                if len(text or "") > CODE_RESULT_CHARS:
                    # The model gets the head; the whole text stays readable for a while.
                    tool_truncated = True
                    job.result_id = code_mode.keep((user_id, thread_id), text)
                from .. import secret_guard

                # The code held stand-ins (app/code_mode.py); the user and the stored chat get real values.
                def restore():
                    held = secret_guard.map_for(user_id)
                    return secret_guard.restore_text(held, text or ""), {
                        key: secret_guard.restore_text(held, job.trace[key]) for key in ("output", "error") if key in job.trace}

                job.text, restored = await asyncio.to_thread(restore)
                job.trace.update(restored)
            job.done = True
            if trace.get("status") in ("error", "interrupted"):
                await _record_failure(
                    job=job,
                    trace=job.trace,
                    diag=diag,
                    user_id=user_id,
                    thread_id=thread_id,
                    phase=phase,
                    latency_ms=latency_ms,
                )
        except asyncio.CancelledError:
            job.text = "Tool interrupted."
            job.trace = {**job.trace, "name": job.name, "status": "interrupted", "kind": "interrupted", "id": job.event_id}
            job.done = True
            await _record_failure(
                job=job,
                trace=job.trace,
                diag=diag,
                user_id=user_id,
                thread_id=thread_id,
                phase=phase,
                latency_ms=int((time.monotonic() - started) * 1000),
            )
            await persist_now()
            emit({"event": "tool", **job.trace})
            raise
        except CheckpointFailed:
            # A call run_code made could not be saved: the turn ends as it does
            # for a direct call, not as a failed tool.
            raise
        except Exception:
            logger.exception("Tool %s failed", job.name or "unknown")
            job.text = "Tool failed."
            job.trace = {
                **job.trace,
                "name": job.name or "unknown",
                "status": "error",
                "kind": "internal_exception",
                "error": "Tool failed.",
                "id": job.event_id,
            }
            job.done = True
            await _record_failure(
                job=job,
                trace=job.trace,
                diag=diag,
                user_id=user_id,
                thread_id=thread_id,
                phase=phase,
                latency_ms=int((time.monotonic() - started) * 1000),
                exception=traceback.format_exc(limit=30),
            )
        if not job.parent:
            await persist_now()
        tool_trace = dict(job.trace)
        extra_perm = None
        if job.name == "propose_skill" and tool_trace.get("status") == "done" and tool_trace.get("proposal_id"):
            extra_perm = {
                "event": "permission",
                "kind": "skill_save",
                "status": "pending",
                "id": str(tool_trace.get("proposal_id") or "")[:64],
                "slug": str(tool_trace.get("slug") or tool_trace.get("preview") or "")[:64],
                "description": str(tool_trace.get("description") or "")[:1024],
                "overwrite": bool(tool_trace.get("overwrite")),
                "enable": bool(tool_trace.get("enable", True)),
                "files": list(tool_trace.get("files") or [])[:50],
                "origin_existing": str(tool_trace.get("origin_existing") or "")[:40],
            }
        if job.name == "propose_task" and tool_trace.get("status") == "done" and isinstance(tool_trace.get("card"), dict):
            extra_perm = {**tool_trace["card"], "event": "permission", "kind": "task_save", "status": "pending",
                          "id": str(tool_trace.get("proposal_id") or "")[:64]}
        for key in ("proposal_id", "overwrite", "enable", "files", "origin_existing", "slug", "card"):
            tool_trace.pop(key, None)
        emit({"event": "tool", "id": job.event_id, **tool_trace})
        if extra_perm:
            emit(extra_perm)
        if job.parent and (checkpoint or job.loaded_skills):
            await persist_now()
        return tool_truncated if "tool_truncated" in locals() else None

    async def run_child(parent: ToolJob, name: str, args: dict, probe: bool = False) -> tuple[str, dict]:
        """One run_code call as a job of this round, through run_job."""
        n = child_counts[parent.event_id] = child_counts.get(parent.event_id, 0) + 1
        child = ToolJob(orig_index=parent.orig_index, call_id=parent.call_id, name=name,
                        arguments=json.dumps(args, ensure_ascii=False, separators=(",", ":")), event_id=f"{parent.event_id}_c{n}",
                        parent=parent.event_id, probe=probe)
        parents[child.event_id] = parent.event_id
        if name in _CHILD_ROW_CAPPED:
            child_reads[parent.event_id] = child_reads.get(parent.event_id, 0) + 1
            if child_reads[parent.event_id] > _CHILD_READ_ROWS:
                unshown.add(child.event_id)
        jobs.append(child)
        # Phase "code" marks it in the failure log as a call the code made.
        await run_job(child, "code")
        # The code has the result now; the round keeps only what summaries
        # need (a 2 MB read or a 400 KB write must not stay for the round).
        text, child.text = child.text, ""
        child.arguments = json.dumps(_child_summary_args(name, args), ensure_ascii=False)
        child_trace = child.trace
        if hasattr(child, "_fuse_stderr"):
            child_trace = {**child_trace, "_fuse_stderr": child._fuse_stderr}
        if getattr(child, "_fuse_masked", False):
            child_trace = {**child_trace, "_fuse_masked": True}
        if name == "get_command_output" and child_trace.get("execution_status") == "running":
            # The wait's row is done; the code asked for the command's state.
            return text, {**child_trace, "status": "running"}
        return text, child_trace

    def code_background(job: ToolJob, run_coding: bool, scope: str = "") -> code_mode.Background:
        """How a run_code of this round moves to the background: the calls it
        makes there run here, without rows and with an unattended gate (a call
        that would ask is refused), and a command job carries its result."""
        gate = permissions_mod.Gate(
            user_id=user_id,
            thread_id=thread_id,
            run_id=str(session.get("run_id") or ""),
            requester=session.get("requester") or {"role": "main"},
            unattended=True,
            notify=lambda obj: None,
            cancel=None,
            scope=scope or job.event_id,
        )
        made = itertools.count(1)

        async def call(name: str, args: dict, probe: bool = False) -> tuple[str, dict]:
            child = ToolJob(orig_index=job.orig_index, call_id=job.call_id, name=name,
                            arguments=json.dumps(args, ensure_ascii=False, separators=(",", ":")), event_id=f"{job.event_id}_b{next(made)}",
                            parent=job.event_id, probe=probe)
            started = time.monotonic()
            try:
                text, trace = await dispatch(child, gate, coding=run_coding)
            except Exception:
                logger.exception("Background run_code call %s failed", name)
                text, trace = "Tool failed.", {"name": name, "status": "error", "kind": "internal_exception",
                                               "error": "Tool failed."}
            trace = dict(trace)
            trace.pop("_fuse_loaded_skills", None)
            fuse_stderr = trace.pop("_fuse_stderr", None)
            fuse_masked = bool(trace.pop("_fuse_masked", False))
            latency_ms = int((time.monotonic() - started) * 1000)
            # A command's envelope has text even when its output is empty.
            if not isinstance(trace.get("output_chars"), int):
                trace["output_chars"] = len(text or "")
            tool_stats.record(name, trace, phase="code_bg", os=await stats_os(child), **stats, latency_ms=latency_ms,
                              in_chars=len(child.arguments), probe=probe)
            # Nothing shows a picture once the turn has gone on.
            if trace.pop("image", None) is not None:
                text = (text or "") + ("\n[Image unavailable: run_code moved to the background, so no picture is shown; "
                                       "no pixels delivered.]")
            if trace.get("status") in ("error", "interrupted"):
                child.trace = trace
                await _record_failure(job=child, trace=trace, diag=diag, user_id=user_id, thread_id=thread_id,
                                      phase="code_bg", latency_ms=latency_ms)
            if fuse_stderr is not None or fuse_masked:
                extra = {**({"_fuse_stderr": fuse_stderr} if fuse_stderr is not None else {}),
                         **({"_fuse_masked": True} if fuse_masked else {})}
                return text, {**trace, **extra}
            return text, trace

        async def launch(description: str, finish) -> str:
            from .. import command_jobs, secret_guard

            async def runner(sink):
                text, ok = await finish()
                # Checked like a run_code result in the round; the code held stand-ins, and the
                # stored result reads real values, as a run_code row does.
                text = injection_probe.annotate(text)
                held = await asyncio.to_thread(secret_guard.map_for, user_id)
                return SimpleNamespace(exit_status=0 if ok else 1, output=secret_guard.restore_text(held, text))

            rec = await command_jobs.launch_async(
                user_id=user_id, host_id=0, host="", thread_id=thread_id, run_id=str(session.get("run_id") or "") or None,
                command=f"run_code: {description}", cwd="", background=True,
                timeout_ms=command_jobs.BACKGROUND_DEFAULT_MS, runner=runner, kind="code", description=description,
                on_prestart_cancel=getattr(finish, "on_prestart_cancel", None),
            )
            return str(rec["id"])

        from .. import command_jobs

        return code_mode.Background(call=call, launch=launch, limit_ms=command_jobs.BACKGROUND_DEFAULT_MS)

    def _job_phase(name: str) -> str:
        if name == "web_search":
            return "search"
        if name == "fetch_url":
            return "fetch"
        if name in ARTIFACT_TOOL_IDS:
            return "artifact"
        if name in ("search_tools", "load_skill", "todo_write", "propose_skill", "propose_task", "search_models",
                    "read_transcript", "remember", "recall", "forget", *HISTORY_TOOL_IDS):
            return "meta"
        if name == "spawn_subagent":
            return "spawn"
        if name in ("get_subagent_output", "kill_subagent"):
            return "join"
        return "other"

    async def worker():
        try:
            # Coding steps are capped only at what one transcript row may hold;
            # chat replies keep a tighter per-step cap.
            call_cap = MAX_TOOL_CALLS if coding else MAX_CALLS_PER_ROUND
            for j in jobs:
                over_cap = j.orig_index >= call_cap
                if over_cap or (code_only and j.name not in code_mode.CODE_ONLY_DIRECT):
                    # Refuse before ordering, running events or job lookups: a
                    # hidden kill_command must not even settle a real job's row.
                    if over_cap:
                        extra = "Too many tool calls in one step; extra calls were ignored."
                    elif j.name in code_mode.CODE_ONLY_HIDDEN and (helpers is None or j.name in helpers):
                        example = 'read_result("id")' if j.name == "read_result" else f"{j.name}({{...}})"
                        extra = (f"{j.name} is not a tool of its own in this session: call it inside run_code, "
                                 f"e.g. `await {example}`.")
                    else:
                        extra = "This tool is not available in this session. Use only the tools and run_code helpers offered."
                    j.text = extra
                    j.trace = {
                        "name": j.name,
                        "status": "error",
                        "kind": "over_call_cap" if over_cap else "not_in_mode",
                        "error": extra,
                        "id": j.event_id,
                    }
                    j.done = True
                    tool_stats.record(j.name, j.trace, **stats, in_chars=len(j.arguments or ""))
                    await _record_failure(
                        job=j,
                        trace=j.trace,
                        diag=diag,
                        user_id=user_id,
                        thread_id=thread_id,
                        phase="queue",
                    )
                    emit({"event": "tool", **j.trace})
                    continue
            await persist_now()
            # Independent calls run concurrently: the old phase chain (spawn →
            # join → shell → search) made a 75s foreground spawn or a long
            # join freeze every file/shell/search call in the same step.
            # Host effects keep call order per host, though: a write, edit,
            # shell command, or kill waits for every earlier call on the same
            # host, and a file read waits for earlier mutations there, so
            # "edit A; edit A; run tests" in one step behaves as written while
            # one command per host still runs in parallel. Artifact writes keep
            # their own order. Fetches run after this step's searches so a
            # page read sees their result URLs in allowed_urls, bounded by
            # the semaphore. Transcript order comes from jobs[], not
            # completion order.
            sem = asyncio.Semaphore(FETCH_CONCURRENCY)

            async def run_one(j):
                if j.name == "fetch_url":
                    async with sem:
                        await run_job(j, "fetch")
                else:
                    await run_job(j, _job_phase(j.name))

            # The gate: a host-changing call does not run once an earlier one
            # on its host failed in this step, so dependent calls sent
            # together stop at the first failure. A user stop is not a
            # failure: run_job settles those calls as interrupted.
            gate_seen: list[tuple[ToolJob, str]] = []
            causes: dict[str, tuple[ToolJob, str]] = {}

            async def run_after(deps, j, earlier=()):
                if deps:
                    # wait, never gather: a cancelled gather cancels what it waits on, 2^N times
                    # over a chain of N calls on one host (code_mode._Run._answer).
                    await asyncio.wait(deps)
                if not cancel.is_set():
                    for e in earlier:
                        what = _gate_failure(e, jobs) if e.done else ""
                        if what:
                            await skip(j, *causes.get(e.event_id, (e, what)))
                            return
                await run_one(j)

            async def skip(j, cause, what):
                causes[j.event_id] = (cause, what)
                try:
                    args = json.loads(cause.arguments or "{}")
                except (ValueError, RecursionError):
                    args = {}
                said = " ".join(f"{cause.name} {code_mode.subject(args if isinstance(args, dict) else {})}".split())
                j.text = (f"[Fuse] Not run: {said} {what} earlier in this step. Calls that change a host run in "
                          "order and stop at the first failure. Send this call again when it is still needed.")
                # Not logged as a tool failure: the gate worked, no tool failed.
                # The row still names what was held back.
                shown = {k: v for k, v in _running_event(j).items()
                         if k in ("host", "path", "command", "cwd", "description", "code")}
                j.trace = {"name": j.name, **shown, "status": "error", "kind": "not_run", "error": j.text, "id": j.event_id}
                j.done = True
                tool_stats.record(j.name, j.trace, phase="code" if j.parent else "", os=await stats_os(j), **stats,
                                  in_chars=len(j.arguments or ""))
                await persist_now()
                emit({"event": "tool", **j.trace})

            search_tasks: list[asyncio.Task] = []
            host_seen: list[tuple[asyncio.Task, bool, str]] = []
            artifact_seen: list[asyncio.Task] = []
            active = [j for j in jobs if j.trace.get("kind") != "over_call_cap"]
            ordered = [j for j in active if j.name != "fetch_url"] + [j for j in active if j.name == "fetch_url"]
            # The gate compares real hosts: an omitted host is the bound one, so a
            # failure on another named host stops nothing here. run_code names
            # no host and may change any, so it gates against every host.
            bound = ""
            if sum(j.name in _HOST_MUTATING_TOOLS for j in active) > 1:
                _, _, bound = await load_host_meta()
            async with asyncio.TaskGroup() as tg:
                for j in ordered:
                    if j.done:
                        # A refused direct host change (not_in_mode) still blocks later
                        # changes on that host, as if it had failed in run_job.
                        if j.name in _HOST_MUTATING_TOOLS and j.name != "kill_command":
                            if j.name in _ALL_HOSTS:
                                gate_host = ""
                            else:
                                try:
                                    raw_host = json.loads(j.arguments or "{}").get("host")
                                except (ValueError, AttributeError, RecursionError):
                                    raw_host = None
                                gate_host = "" if isinstance(raw_host, list) else (
                                    (raw_host.strip().lower() if isinstance(raw_host, str) else "") or bound
                                )
                            gate_seen.append((j, gate_host))
                        continue
                    host = (_host_key(j.arguments) if j.name in (_HOST_MUTATING_TOOLS | _HOST_READ_TOOLS) - _ALL_HOSTS
                            else "")
                    if j.name == "fetch_url":
                        deps = list(search_tasks)
                    elif j.name in _HOST_MUTATING_TOOLS:
                        deps = [t for t, _, h in host_seen if _same_host(h, host)]
                    elif j.name in _HOST_READ_TOOLS:
                        deps = [t for t, mutating, h in host_seen if mutating and _same_host(h, host)]
                    elif j.name in ARTIFACT_TOOL_IDS:
                        deps = list(artifact_seen)
                    else:
                        deps = []
                    earlier = ()
                    if j.name in _HOST_MUTATING_TOOLS:
                        gate_host = "" if j.name in _ALL_HOSTS else host or bound
                        # kill_command is cleanup: it keeps its order but is never held back.
                        if j.name != "kill_command":
                            earlier = [e for e, h in gate_seen if _same_host(h, gate_host)]
                        gate_seen.append((j, gate_host))
                    task = tg.create_task(run_after(deps, j, earlier))
                    if j.name == "web_search":
                        search_tasks.append(task)
                    elif j.name in _HOST_MUTATING_TOOLS or j.name in _HOST_READ_TOOLS:
                        host_seen.append((task, j.name in _HOST_MUTATING_TOOLS, host))
                    elif j.name in ARTIFACT_TOOL_IDS:
                        artifact_seen.append(task)
        except asyncio.CancelledError:
            raise
        finally:
            cancel.set()
            emit(_SENTINEL)

    wt = asyncio.create_task(worker())
    ht = asyncio.create_task(heartbeat())
    try:
        while True:
            if await request.is_disconnected():
                cancel.set()
                wt.cancel()
                break
            item = await queue.get()
            if item is _SENTINEL:
                break
            yield item
    finally:
        cancel.set()
        failure = None
        for t in (wt, ht):
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                # e.g. a checkpoint that kept failing: settle and persist the
                # jobs below first, then surface it.
                failure = failure or exc
        for j in jobs:
            if not j.done:
                j.text = j.text or "Tool interrupted."
                j.trace = {**j.trace, "name": j.name, "status": "interrupted", "id": j.event_id}
                j.done = True
        await persist_now()
        if failure is not None:
            if isinstance(failure, ExceptionGroup):
                failure = next((e for e in failure.exceptions if isinstance(e, CheckpointFailed)), failure.exceptions[0])
            raise failure
    yield jobs
