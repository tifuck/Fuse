"""Workspace tools on user SSH hosts and connector machines. There is no Fuse-local workspace."""
from __future__ import annotations

import asyncio
import base64
import codecs
import contextlib
import functools
import hashlib
import json
import logging
import ntpath
import posixpath
import re
import shlex
import stat
import time
import traceback
import weakref
from contextvars import ContextVar
from typing import NamedTuple
from uuid import uuid4

from . import hosts
from .hosts import HostError
from .vault import VaultLocked

# workspace_ops: responsibility modules extracted from this file. These
# imports are also the stable surface callers and tests patch on app.workspace.
from .workspace_ops import project_roots
from .workspace_ops.common import (
    WorkspaceError,
    _agent_error,
    _args,
    _as_bool,
    _enrich_agent_data,
    _exec_fail_detail,
    _exec_text,
    _int_arg,
    _is_generic_mutation_error,
    _pipe_ok_exit,
    _quote_host_path,
    _require,
    join_wait_s,
)
from .workspace_ops.instructions import (
    AGENTS_FILENAMES,
    AGENTS_MAX,
    _AGENTS_BASENAMES,
    _agents_cache,
    _agents_cache_put,
    _agents_fail,
    _agents_last_good,
    invalidate_agents_cache,
    last_project_agents,
    listing_names,
    pick_agents_name,
    unlabel_host,
)
from .workspace_ops.previews import (
    _NO_CLOSE_MATCH,
    _NOT_FOUND_HINT,
    _READ_MAX_LINE,
    _REPLACE_FILE_MAX,
    _apply_replace,
    _closest_match,
    _edit_first_line,
    _edit_snippet,
    _multi_diff,
    _parse_edits,
    _post_edit_snippet,
    _read_render,
    _replace_preview,
    _whole_lines,
)
from .workspace_ops.search_cmds import (
    _CODE_GLOB_MAX_PATHS,
    _CODE_GREP_MAX_MATCHES,
    _GLOB_MAX_PATHS,
    _GREP_DEFAULT_MATCHES,
    _GREP_MAX_CONTEXT,
    _GREP_MAX_MATCHES,
    _GREP_MAX_PATTERN,
    _GREP_TIMEOUT,
    _LIST_SCAN_MAX,
    _SEARCH_SKIP_DIRS,
    _ere_char,
    _glob_search_cmd,
    _glob_to_ere,
    _grep_include_arg,
    _grep_max_matches,
    _grep_search_cmd,
    _scope_glob,
    _search_skip_name,
    _tree_cmd_posix,
)
from .workspace_ops.search_render import (
    _CODE_SEARCH_OUT_CHARS,
    _SEARCH_OUT_CHARS,
    _clip_note,
    _filter_grep_include,
    _format_search_lines,
    _glob_order_arg,
    _glob_result,
    _grep_mode_arg,
    _pack_search_rows,
    _render_grep_output,
    _reroot_lines,
    _search_status,
    _search_target,
    _strip_connector_clip,
)
from .workspace_ops.transport import (
    _AgentExec,
    _ExecResult,
    _PGID_DIR,
    _SSH_BEGIN,
    _agent_cwd,
    _agent_exec_failure,
    _agent_job_output,
    _agent_output_complete,
    _agent_timed_out,
    _as_text,
    _is_sleep_command,
    _probe_cmd,
    _ps_literal,
    _ps_path_expr,
    _shell_prefix,
    _ssh_job_script,
    _ssh_kill_script,
    _ssh_tool_script,
    _strip_begin,
    _unbuffered,
)

logger = logging.getLogger(__name__)

# A command starts at the beginning of a line, after a separator (; & | or a
# newline), or inside a subshell/substitution. The denylist targets the named
# catastrophic forms only; it is not a sandbox (the permission gate is).
# With a gate these forms always raise the ask card (never Jev, never a grant)
# and run on the user's own Allow or on bypass; gateless callers are blocked.
# Before the command itself may come assignments (FOO=1 sudo), a ! and
# wrappers with their options and plain values (env -i, nice -n 5,
# timeout -s KILL 5, stdbuf -oL); a shell's -c may follow other options.
# Programs that run a command from their arguments (strace -o log cmd,
# nsenter -t 1 -m cmd, tmux new -d 'cmd', su -c cmd) may put any words first.
# Blanks at a command start never cross a newline ([^\S\n]): ^ matches at every
# line, and \s there rescanned the rest of the text from each one. For the same
# reason a runner's words before its command, and kill's before -1, are
# bounded ({0,16}): unbounded, each runner word rescanned the rest of the text.
_CMD_ASSIGN = r"(?:[A-Za-z_]\w*=\S*[^\S\n]+)*"
_CMD_WRAP_ARG = r"(?:-\S*|\d\S*|(?-i:[A-Z][A-Z0-9_]*))"
_CMD_RUNNERS = (
    r"strace|ltrace|script|tmux|screen|systemd-run|systemd-inhibit|nsenter|unshare|chroot|schroot|setpriv"
    r"|bwrap|proot|firejail|flock|runuser|su|sg|dbus-launch|dbus-run-session|fakeroot|xvfb-run|valgrind"
)
_CMD_START = (
    r"(?:(?:^|[;&|(`{]|\$\()[^\S\n]*(?:![^\S\n]*)?" + _CMD_ASSIGN
    + r"|\b(?:then|do|else|exec|command|builtin|xargs|env|nohup|time|nice|ionice|eval|setsid|busybox"
    r"|timeout|stdbuf|chrt|taskset|watch|unbuffer)(?:\s+" + _CMD_WRAP_ARG + r")*\s+" + _CMD_ASSIGN + r"['\"]?"
    r"|(?<![\w.-])(?:" + _CMD_RUNNERS + r")(?:\s+[^\s;&|()`]+){0,16}?\s+['\"]?"
    r"|\b(?:(?:ba|z|k|c|da|fi|tc|a)?sh(?:\.exe)?|pwsh|powershell(?:\.exe)?)\s+(?:-\S+\s+)*-[a-z]*c(?:ommand)?\s+['\"]?)"
)
_DENY = re.compile(
    _CMD_START
    # /sbin/reboot, ./bin/sudo: a command named by its path is the same command
    + r"(?:[^\s;&|()'\"`]*/)?"
    + r"(?:"
    # rm of the filesystem root itself: rm -rf /, rm -rf /*, --no-preserve-root
    # (flag tokens are whitespace-separated so the loop cannot backtrack exponentially)
    r"rm\s+(?:-[\w-]+\s+)*(?:-[\w-]+)?(?:/\*?|--no-preserve-root\b)(?=\s|$|[;&|)])"
    r"|mkfs(?:\.\w+)?\b"
    r"|(?:shutdown|reboot|poweroff|halt)\b"
    r"|(?:sudo|doas|pkexec)\b"
    r"|systemctl\s+(?:-\S+\s+)*(?:reboot|poweroff|halt|kexec|suspend|hibernate|hybrid-sleep|suspend-then-hibernate)\b"
    r"|systemctl\s+(?:-\S+\s+)*(?:start|isolate)\s+(?:-\S+\s+)*(?:reboot|poweroff|halt|kexec)(?:\.target)?\b"
    r"|loginctl\s+(?:-\S+\s+)*(?:reboot|poweroff|halt|kexec|suspend|hibernate)\b"
    r"|telinit\b"
    r"|init\s+[06](?=\s|$|[;&|)])"
    # pid -1 signals every process the caller may signal
    r"|kill\b(?:[^\S\n]+[^\s;&|]+){0,16}?[^\S\n]*\s-1(?=\s|$|[;&|)])"
    # recursive world-writable on the root
    r"|chmod\s+(?=(?:-\w+\s+)*-R\s)(?:-\w+\s+)*0?777\s+/(?=\s|$|[;&|)])"
    r"|chmod\s+(?:-\w+\s+)*0?777\s+(?:-\w+\s+)*-R\s+/(?=\s|$|[;&|)])"
    r")",
    re.I | re.M,
)
_DENY_REMOTE = re.compile(_CMD_START + r"(?:ssh|scp|sftp)(?![\w-])", re.I | re.M)
# A gated caller also asks for these words anywhere in a command, where no
# command start shows that they run: a program can run them from its
# arguments or a variable can (c=sudo; $c id). A false hit (man ssh) costs
# one card, never a block.
_DENY_WORD = re.compile(
    r"(?<![\w.-])(?:sudo|doas|pkexec|su|ssh|scp|sftp|reboot|shutdown|halt|poweroff|telinit|mkfs(?:\.\w+)?)"
    r"(?:\.exe)?(?!\w|[.-]\w|/)"
    r"|(?<![\w.-])init\s+[06](?![\w.-])",
    re.I,
)
RESERVED = frozenset({"local", "localhost", "127.0.0.1", ""})
# Glob patterns are shell-quoted, so the only characters refused are those
# that signal a shell pipeline or a regex/comma list rather than a glob.
# Real names such as +page.svelte, @scope, "My File.md" are allowed.
_GLOB_BAD = re.compile(r"[|;<>`$\"\\]")
_GLOB_BAD_WIN = re.compile(r"[|;<>`$\"]")
# shutdown.exe at a command start, by its path, or run by Start-Process
# (saps, start) or cmd /c.
_DENY_WIN = re.compile(
    r"(?:Stop-Computer|Restart-Computer|Format-Volume|Clear-Disk"
    r"|(?:(?:^|[;&|({])[^\S\n]*|\b(?:start-process|saps|start)\s+(?:-\w+\s+)*|\bcmd(?:\.exe)?\s+(?:/\w+\s+)*/[ck]\s+)"
    r"(?:[^\s;&|()'\"`]*[\\/])?shutdown(?:\.exe)?\b)",
    re.I | re.M,
)
_exec_times: dict[tuple[int, int], list[float]] = {}
_SSH_OUT_MAX = 65_536
_SFTP_MUTATION_S = 120
_SFTP_REWRITE_S = 45
_SFTP_CLOSE_S = 5
# OpenCode read tool: 2000 lines, 50KB, lines longer than 2000 chars truncated in place.
_READ_DEFAULT_LIMIT = 2000
_READ_MAX_LINES = 2000
_READ_MAX_BYTES = 50 * 1024
_READ_MAX_CHARS = _READ_MAX_BYTES  # rendered bytes, including "N: " prefixes
# read_file inside run_code: raw text, the whole file up to this many characters.
_RAW_READ_MAX = 2_000_000
_LIST_MAX_ENTRIES = 400
# Vendor/build trees rg would still walk when there is no .gitignore, and that
# grep -R always walks. Same names the Windows connector skips in WalkDir.


def _parse_timeout_ms(raw, default: int) -> int:
    """Milliseconds. Values under 1000 are legacy seconds; blank or junk is default."""
    if raw is None or raw == "":
        return default
    try:
        val = int(float(raw))
    except (TypeError, ValueError, OverflowError):
        return default
    if val <= 0:
        return default
    if val < 1000:
        val = val * 1000
    return val


def _command_timeouts(args: dict, background: bool) -> tuple[int, int]:
    """(kill_after_ms, foreground_wait_ms) for one shell call.

    Foreground waits its own timeout (default 2 min, ceiling 10) and then moves
    to the background, which gets 30 minutes from the move. A command started
    in the background gets 30 minutes, or the requested timeout up to 2 hours,
    and no foreground wait.
    """
    from .command_jobs import (
        BACKGROUND_DEFAULT_MS, BACKGROUND_MAX_MS, FOREGROUND_DEFAULT_MS, FOREGROUND_MAX_MS,
    )

    raw = args.get("timeout")
    if background:
        requested = _parse_timeout_ms(raw, BACKGROUND_DEFAULT_MS)
        return max(1_000, min(requested, BACKGROUND_MAX_MS)), 0
    requested = _parse_timeout_ms(raw, FOREGROUND_DEFAULT_MS)
    wait = max(1_000, min(requested, FOREGROUND_MAX_MS))
    return wait + BACKGROUND_DEFAULT_MS, wait


# Runs grep over one xargs batch under the shared deadline. No-match (1) and
# a closed pipe (SIGPIPE) are not failures; a spent deadline stops xargs
# (255 -> xargs exit 124, which reads as a timeout).


def _error_rec(name: str, msg: str, *, host: str = "", kind: str = "", extra: dict | None = None) -> dict:
    rec = {"name": name, "status": "error", "error": msg, "kind": kind or _error_kind(msg)}
    if host:
        rec["host"] = host
    if extra:
        rec.update(extra)
    return rec


def _error_kind(msg: str) -> str:
    from . import tool_failures

    return tool_failures.classify(msg)


async def _agent_probe_file(user_id, host_id, path: str, *, windows: bool) -> dict | None:
    """Stat a file on a connector to explain a generic mutation failure.

    Best effort: any transport problem returns None and the original error
    stands. Read-only; never part of a retry.
    """
    try:
        data = await _agent_call(
            user_id,
            host_id,
            "exec",
            {"cwd": "~", "cmd": _probe_cmd(path, windows=windows), "timeout_ms": 8000},
            12,
        )
    except WorkspaceError:
        return None
    if not data.get("ok") and not _pipe_ok_exit(data.get("exit"), _exec_text(data), no_match_ok=False):
        return None
    lines = [ln.strip() for ln in str(data.get("out") or "").splitlines() if ln.strip()]
    if not lines:
        return None
    info: dict = {"kind": "", "size": None, "writable": None, "parent": ""}
    head = lines[0].lower()
    if head in ("dir", "missing"):
        info["kind"] = head
    elif head.isdigit():
        info["kind"] = "file"
        info["size"] = int(head)
        info["writable"] = (lines[1].lower() == "w") if len(lines) > 1 and lines[1].lower() in ("w", "nw") else None
    else:
        return None
    parent = lines[-1].lower() if len(lines) > 1 else ""
    info["parent"] = parent if parent in ("dw", "dnw", "dmiss") else ""
    return info


async def _agent_read_sample(user_id, host_id, path: str) -> str:
    """First raw page via the connector read op: carriage returns intact."""
    try:
        data = await _agent_call(user_id, host_id, "read", {"path": path, "offset": 1, "limit": _READ_MAX_LINES}, 20)
    except WorkspaceError:
        return ""
    if not data.get("ok"):
        return ""
    sample = str(data.get("out") or "")
    return "" if _agent_read_clipped(data, sample) else sample


# Pages a failed connector edit reads back for its closest-match hint (10k
# lines); a longer file goes without the hint rather than paying for it.
_CLOSEST_READ_PAGES = 5
_EDIT_INDEX = re.compile(r"\bedit (\d+) of \d+\b")


def _renumbered(exc: WorkspaceError, kept: list[int], total: int) -> WorkspaceError:
    """A connector's edit error naming the edit by its number in the model's
    own list, which still counts the no-op edits _parse_edits left out."""
    if len(kept) == total:
        return exc
    match = _EDIT_INDEX.search(exc.detail)
    if match and 1 <= int(match.group(1)) <= len(kept):
        detail = f"{exc.detail[:match.start()]}edit {kept[int(match.group(1)) - 1]} of {total}{exc.detail[match.end():]}"
    elif not match and exc.detail.startswith("old_string"):
        detail = f"edit {kept[0]} of {total}: {exc.detail}\nNo edits were applied."
    else:
        return exc
    return WorkspaceError(detail, exc.status_code, extra=exc.extra)


async def _agent_read_text(user_id, host_id, path: str, pages: int = _CLOSEST_READ_PAGES) -> str:
    """Raw file text via the connector read op, page by page, carriage
    returns intact. Stops at the first short, clipped or failed page."""
    parts: list[str] = []
    for page in range(pages):
        try:
            data = await _agent_call(
                user_id, host_id, "read",
                {"path": path, "offset": 1 + page * _READ_MAX_LINES, "limit": _READ_MAX_LINES}, 20,
            )
        except WorkspaceError:
            break
        if not data.get("ok"):
            break
        out, clipped = _strip_connector_clip(str(data.get("out") or ""), bool(data.get("truncated")))
        parts.append(out)
        if clipped or out.count("\n") < _READ_MAX_LINES:
            break
    return "".join(parts)


async def _connector_closest_match(user_id, host_id, path: str, edits, error: str) -> str:
    """The SSH path's closest-text hint for a connector edit that missed.

    Connectors only say "not found", so a model that mistyped indentation
    (tabs for spaces) could not see why and resent the same edit. Read the
    file back, on this failure path only, replay the edits before the one
    that missed (they were applied in memory, then dropped), and point at
    the text it most resembles."""
    match = _EDIT_INDEX.search(error)
    index = int(match.group(1)) - 1 if match else 0
    if not 0 <= index < len(edits):
        return ""
    text = await _agent_read_text(user_id, host_id, path)
    if not text:
        return ""
    for old, new, replace_all in edits[:index]:
        try:
            text, _count = _apply_replace(text, old, new, replace_all, max_bytes=_REPLACE_FILE_MAX)
        except WorkspaceError:
            break
    return _closest_match(text, edits[index][0])


async def _refine_mutation_error(data: dict, exc: WorkspaceError, user_id, host_id, path: str, *, windows: bool, write: bool) -> WorkspaceError:
    """Explain a connector's generic write/replace failure with a read-only probe.

    A failed mutation is never retried as a write; this only replaces the
    error text when the probe proves the cause.
    """
    if not _is_generic_mutation_error(data):
        return exc
    info = await _agent_probe_file(user_id, host_id, path, windows=windows)
    if info is None:
        return exc
    kind, size, parent = info.get("kind"), info.get("size"), info.get("parent")
    detail = ""
    if write:
        # writeFileAtomic/replace publish via temp+rename: what matters is the
        # target type and the parent directory, not an existing file's size.
        if kind == "dir":
            detail = "write target is a directory, not a file"
        elif parent == "dmiss":
            detail = "parent directory does not exist; create it first (mkdir -p)"
        elif parent == "dnw":
            detail = "directory is not writable by the connector user"
    else:
        if kind == "dir":
            detail = "target is a directory, not a file"
        elif kind == "missing":
            detail = "file does not exist"
        elif size is not None and size > _REPLACE_FILE_MAX:
            detail = _too_large_edit()
        elif size is not None and size > 400_000:
            # Legacy connectors (pre-1.3.2) cap whole-file edits at 400000
            # bytes and fail generically; current connectors edit up to
            # _REPLACE_FILE_MAX. Auto-update closes this window.
            detail = (
                f"file too large for this connector's edit limit (400000 bytes; its "
                f"update to {_REPLACE_FILE_MAX} is automatic). Split the change or apply it "
                "with run_terminal_command"
            )
        elif parent == "dnw":
            detail = "directory is not writable by the connector user"
    if not detail:
        return exc
    extra = dict(getattr(exc, "extra", None) or {})
    extra["probed"] = True
    return WorkspaceError(detail, extra=extra)


def _too_large_edit() -> str:
    return (
        f"file too large to edit (maximum {_REPLACE_FILE_MAX} bytes). Split the change "
        "or apply it with run_terminal_command instead"
    )


def _label(alias: str, body: str) -> str:
    text = body if isinstance(body, str) else str(body)
    return f"From host {alias}:\n{text}"


def resolve_host_row(user_id: int, alias: str | None, bound_host_id: int | None):
    if alias:
        key = alias.strip().lower()
        if key in RESERVED:
            raise WorkspaceError("host alias is not allowed")
        row = hosts.host_by_alias(user_id, key)
        if row is None:
            raise WorkspaceError("unknown host alias")
        return row
    if bound_host_id:
        row = hosts.host_row(user_id, bound_host_id)
        if not row:
            raise WorkspaceError("bound host missing")
        if row.get("disabled"):
            raise WorkspaceError("host is disabled")
        return row
    raise WorkspaceError("host is required unless a project is bound")


HOST_LIST_MAX = 32


def host_list(user_id: int, raw) -> list[str]:
    """run_terminal_command's host list: 1-32 known aliases, all Windows or
    all not, since one command only fits one shell."""
    if (not isinstance(raw, list) or not 0 < len(raw) <= HOST_LIST_MAX
            or not all(isinstance(a, str) and a.strip() for a in raw)):
        raise WorkspaceError(f"host must be a list of 1-{HOST_LIST_MAX} host aliases")
    aliases = list(dict.fromkeys(a.strip().lower() for a in raw))
    from . import db

    rows = {row["alias"]: row for row in db.fetchall(
        "SELECT alias,agent_os FROM user_hosts WHERE user_id=? AND disabled=0"
        f" AND alias IN ({','.join('?' for _ in aliases)})", (user_id, *aliases),
    )}
    for alias in aliases:
        if alias in RESERVED or alias not in rows:
            why = "host alias is not allowed" if alias in RESERVED else "unknown host alias"
            raise WorkspaceError(f"{alias}: {why}; nothing ran")
    windows = [a for a in aliases if _is_windows_row(rows[a])]
    if windows and len(windows) < len(aliases):
        other = [a for a in aliases if a not in windows]
        raise WorkspaceError(
            f"host list mixes Windows ({', '.join(windows)}) and Linux ({', '.join(other)}) hosts; "
            "nothing ran. Make one run_terminal_command call per OS"
        )
    return aliases


def _row_get(row, key, default=""):
    try:
        val = row[key]
    except (KeyError, IndexError, TypeError):
        return default
    return default if val is None else val


def _row_id(row) -> int:
    return int(row["id"])


def _row_alias(row) -> str:
    return str(row["alias"])


def _row_default_cwd(row) -> str:
    return str(_row_get(row, "default_cwd") or "")


def host_root(row, bound_host_id: int | None, bound_cwd: str) -> str:
    """Project cwd only applies to the bound host. A named other host uses its own default_cwd."""
    hid = _row_id(row)
    default = _row_default_cwd(row)
    if bound_host_id and int(bound_host_id) == hid and bound_cwd:
        return bound_cwd
    return default


def _is_windows_row(row) -> bool:
    osn = str(_row_get(row, "agent_os") or "").strip().lower()
    return osn.startswith("win")


def _confine(path: str, root: str, *, windows: bool = False) -> str:
    if any(ord(ch) < 32 for ch in path):
        raise WorkspaceError("invalid path: control characters are not allowed")
    if windows:
        return _confine_win(path, root)
    raw = path or "."
    if raw.startswith("~"):
        rest = raw[1:]
        if rest and not rest.startswith("/"):
            raise WorkspaceError("invalid path")
        if ".." in rest.split("/"):
            raise WorkspaceError("path is outside the project root")
        # A home path is inside only a home root (or one the gate relaxed to "").
        base = "~" + root[5:] if (root or "").startswith("$HOME") else root or ""
        if base not in ("", "~"):
            full, root_n = posixpath.normpath(raw), posixpath.normpath(base)
            if root_n != "/" and (not root_n.startswith("~") or (full != root_n and not full.startswith(root_n.rstrip("/") + "/"))):
                raise WorkspaceError(f"{full} is outside the project root {root_n}; use a path inside it")
        return raw
    base = root or ""
    if not base:
        if ".." in raw.split("/"):
            raise WorkspaceError("path is outside the project root")
        if raw.startswith("/"):
            return posixpath.normpath(raw)
        return posixpath.normpath(raw)
    if raw.startswith("/"):
        full = posixpath.normpath(raw)
    else:
        full = posixpath.normpath(posixpath.join(base, raw))
    root_n = posixpath.normpath(base)
    if root_n != "/" and full != root_n and not full.startswith(root_n.rstrip("/") + "/"):
        raise WorkspaceError(f"{full} is outside the project root {root_n}; use a path inside it")
    if ".." in posixpath.normpath(full).split("/"):
        raise WorkspaceError("path is outside the project root")
    return full


def _confine_win(path: str, root: str) -> str:
    from .permissions import _win_trim, expand_temp, is_temp_path

    raw = _win_trim(expand_temp(path or ".", True))
    if raw.startswith("~"):
        rest = raw[1:]
        if rest and not rest.startswith("\\"):
            raise WorkspaceError("invalid path")
        if ".." in [p for p in rest.split("\\") if p]:
            raise WorkspaceError("path is outside the project root")
        # A home path is inside only a home root (or one the gate relaxed to
        # ""); %TEMP% expands to a home path and is always allowed.
        base = re.sub(r"^(?:%USERPROFILE%|\$HOME)", "~", (root or "").replace("/", "\\"), flags=re.I)
        if base not in ("", "~") and not is_temp_path(raw, True):
            full, root_n = ntpath.normpath(raw).lower(), ntpath.normpath(base).lower().rstrip("\\")
            if not root_n.startswith("~") or (full != root_n and not full.startswith(root_n + "\\")):
                raise WorkspaceError(f"{ntpath.normpath(raw)} is outside the project root {base}; use a path inside it")
        return "~" + rest
    base = (root or "").replace("/", "\\")
    if not base:
        if ".." in [p for p in raw.replace("/", "\\").split("\\") if p]:
            raise WorkspaceError("path is outside the project root")
        return ntpath.normpath(raw)
    if re.match(r"^[A-Za-z]:", raw) or raw.startswith("\\\\"):
        full = ntpath.normpath(raw)
    else:
        full = ntpath.normpath(ntpath.join(base, raw))
    root_n = ntpath.normpath(base)
    root_key = root_n.rstrip("\\")
    full_key = ntpath.normpath(full)
    if full_key.lower() != root_key.lower() and not full_key.lower().startswith(root_key.lower() + "\\"):
        raise WorkspaceError(f"{full_key} is outside the project root {root_n}; use a path inside it")
    if ".." in [p for p in full_key.split("\\") if p]:
        raise WorkspaceError("path is outside the project root")
    return full_key


def _confine_glob(pattern: str, root: str, *, windows: bool = False) -> str:
    bad = _GLOB_BAD_WIN if windows else _GLOB_BAD
    if not pattern:
        raise WorkspaceError("glob pattern is empty")
    if len(pattern) > 200:
        raise WorkspaceError("glob pattern exceeds 200 characters; use a shorter glob like **/*.py")
    if any(ord(ch) < 32 for ch in pattern) or bad.search(pattern) or re.search(r",\s", pattern.split("{")[0]):
        raise WorkspaceError(
            "glob pattern has unsupported characters. Use one glob with *, ?, ** and {a,b}, e.g. **/*.py; "
            "not a regex, a shell pipeline, or a comma-separated list."
        )
    if pattern.startswith("/") or pattern.startswith("~") or (windows and (pattern.startswith("\\") or re.match(r"^[A-Za-z]:", pattern))):
        raise WorkspaceError(
            "glob pattern must be relative (path is outside the project root): "
            "pass the directory in `path` and a relative pattern like `**/*.py`"
        )
    if pattern.startswith("..") or "/.." in pattern or pattern.endswith("/..") or "\\.." in pattern or pattern.endswith("\\.."):
        raise WorkspaceError("path is outside the project root")
    return pattern


def _command_too_long(command: str) -> str:
    if len(command) > 8000:
        return f"command is {len(command)} characters; the limit is 8000. Put a long script in a file with write_file and run that file"
    return ""


def _unquoted(text: str, windows: bool) -> str:
    """The words as the shell reads them: \\sudo, s\\udo, "sudo" and 'sudo' all
    run sudo (PowerShell escapes with a backtick, keeps backslashes, and joins
    strings with +: 'Stop-'+'Computer')."""
    if windows:
        text = re.sub(r"['\"]\s*\+\s*['\"]", "", text.replace("`", ""))
    else:
        text = re.sub(r"\\(.)", r"\1", text, flags=re.S)
    return re.sub(r"[\"']", "", text)


def denied(command: str, *, windows: bool = False) -> str | None:
    raw = command or ""
    for text in (raw, _unquoted(raw, windows)):
        if _DENY.search(text):
            return "command blocked by denylist"
        if _DENY_REMOTE.search(text):
            return "command blocked by denylist (no ssh/scp/sftp hops from a host; add that machine as its own host, and use copy_file to copy files between hosts)"
        if windows and _DENY_WIN.search(text):
            return "command blocked by denylist"
    return None


_PRIVILEGE_WORD = re.compile(r"(?<![\w.-])(?:sudo|doas|pkexec)(?:\.exe)?(?!\w|[.-]\w|/)", re.I)
PRIVILEGE_REASON = "it runs a command with sudo, doas or pkexec"


def privilege_only(command: str, *, windows: bool = False) -> bool:
    """A denylist hit owed only to sudo, doas or pkexec: with those words taken
    out nothing on the denylist is left (sudo rm -rf / still has rm -rf /).
    Auto's judge may decide such a command; any other hit is the user's alone."""
    rest = _PRIVILEGE_WORD.sub(" ", command or "")
    return not (denied(rest, windows=windows) or names_denied(rest, windows=windows))


def names_denied(command: str, *, windows: bool = False) -> str | None:
    """A denylisted word anywhere in the command. Only for gated callers, where
    it raises the ask card like a denylist hit; denied() stays the block."""
    raw = command or ""
    for text in (raw, _unquoted(raw, windows)):
        if _DENY_WORD.search(text):
            return "it names a privilege, remote or power command (sudo, ssh, reboot, ...)"
    return None


def _rate_ok(user_id: int, host_id: int) -> None:
    now = time.monotonic()
    key = (int(user_id), int(host_id))
    q = _exec_times.setdefault(key, [])
    q[:] = [t for t in q if now - t < 60]
    if len(q) >= 180:
        raise WorkspaceError("exec rate limit (180/min on this host)")
    q.append(now)


def cancel_run_jobs(run_id: str) -> None:
    """Cancel background shell jobs owned by a chat run (Stop/cancel path)."""
    from . import command_jobs

    command_jobs.cancel_run(run_id)


def _relax_paths(args: dict, base: str, windows: bool, name: str = "") -> None:
    """After an allowed call outside the working root, rewrite relative targets
    absolute so empty-root confinement accepts them (it rejects leftover '..'
    segments). Omitted targets keep defaulting to the working root rather
    than to whatever the empty root means on the host (home)."""
    if base and base not in ("~", "$HOME", "%USERPROFILE%"):
        if name in ("run_terminal_command", "monitor") and not args.get("cwd"):
            args["cwd"] = base
        elif name in ("list_dir", "grep", "glob") and not args.get("path"):
            args["path"] = base
    for key in ("path", "cwd"):
        raw = args.get(key)
        if not isinstance(raw, str) or not raw:
            continue
        if raw.startswith(("/", "~", "$HOME", "%USERPROFILE%")) or (windows and raw[:13].lower() == "%userprofile%"):
            continue
        if windows:
            raw2 = raw.replace("/", "\\")
            # %TEMP% is absolute too (_confine_win expands it). Joined onto the
            # base it became <project>\%TEMP%\..., which nothing expands.
            if re.match(r"^[A-Za-z]:", raw2) or raw2.startswith("\\\\") or raw2[:6].lower() == "%temp%":
                continue
            b = (base or "~").replace("/", "\\")
            if b in ("~", "$HOME", "%USERPROFILE%", ""):
                b = "~"
            args[key] = ntpath.normpath(ntpath.join(b, raw2))
        else:
            b = base if base and base not in ("~", "$HOME") else "~"
            args[key] = posixpath.normpath(posixpath.join(b, raw))


# The host row this tool call resolved: _is_agent/_agent_version read it
# instead of re-reading user_hosts (on the event loop) once per helper.
_call_host: ContextVar[dict | None] = ContextVar("fuse_workspace_call_host", default=None)


async def execute(name: str, arguments: str, *, user_id: int, bound_host_id=None, bound_cwd="", run_id: str = "", thread_id: int | None = None, on_started=None, on_output=None, gate=None, raw: bool = False) -> tuple[str, dict]:
    with host_scope(None):
        return await _execute(name, arguments, user_id=user_id, bound_host_id=bound_host_id, bound_cwd=bound_cwd,
                              run_id=run_id, thread_id=thread_id, on_started=on_started, on_output=on_output,
                              gate=gate, raw=raw)


@contextlib.contextmanager
def host_scope(row):
    token = _call_host.set(row)
    try:
        yield
    finally:
        _call_host.reset(token)


def _call_settings_and_host(user_id: int, name: str, host, bound_host_id) -> tuple[str, dict | None, Exception | None]:
    """The permission mode and the host row in one hop. The row's error is
    returned, not raised: _execute raises it where it looked the row up."""
    mode = hosts.settings_for(user_id).get("permission_mode") or "project"
    if name == "kill_command" or (host is not None and not isinstance(host, str)):
        return mode, None, None
    try:
        return mode, resolve_host_row(user_id, host, bound_host_id), None
    except Exception as exc:
        return mode, None, exc


async def _execute(name: str, arguments: str, *, user_id: int, bound_host_id, bound_cwd, run_id: str, thread_id: int | None, on_started, on_output, gate, raw: bool) -> tuple[str, dict]:
    try:
        args = _args(arguments)
    except WorkspaceError as exc:
        return exc.detail, _error_rec(name, exc.detail, kind="invalid_arguments")
    if name == "get_command_output":
        return await _job_output(user_id, args, thread_id=thread_id, run_id=run_id)
    mode, row, row_error = await asyncio.to_thread(
        _call_settings_and_host, user_id, name, args.get("host"), bound_host_id)
    writes = name in ("write_file", "search_replace", "run_terminal_command", "monitor", "kill_command", "copy_file")
    if mode == "read_only" and writes:
        msg = "permission mode is read_only"
        return msg, _error_rec(name, msg, kind="not_allowed")
    if name == "kill_command":
        return await _job_kill(user_id, args, thread_id=thread_id)
    if args.get("host") is not None and not isinstance(args.get("host"), str):
        # The tool runner splits a valid run_terminal_command list into one
        # call per host; whatever reaches here would otherwise fall back to
        # the bound host.
        detail = "host must be one host alias"
        if name == "run_terminal_command":
            try:
                await asyncio.to_thread(host_list, user_id, args.get("host"))
                # Only run_code's calls are not split.
                detail = ("inside run_code, host takes one alias: make one call per host, e.g. "
                          "await Promise.all(hosts.map((host) => run_terminal_command({command, host})))")
            except WorkspaceError as exc:
                detail = exc.detail
        return detail, _error_rec(name, detail, kind="invalid_arguments")
    try:
        if row_error is not None:
            raise row_error
    except WorkspaceError as exc:
        host = args.get("host") if isinstance(args.get("host"), str) else ""
        from . import monitor as monitor_mod

        url_only = (
            name == "monitor"
            and await asyncio.to_thread(monitor_mod.public_ws_url, str(args.get("url") or ""))
            and not str(args.get("command") or "").strip()
            and not host
        )
        if not url_only:
            return exc.detail, _error_rec(name, exc.detail, host=host)
        row = None
    except VaultLocked:
        return "vault locked", _error_rec(name, "vault locked", kind="vault_locked")
    if name == "copy_file":
        # Several hosts: the source here, the destinations in workspace_ops/copy.py.
        from .workspace_ops import copy as copy_ops

        return await copy_ops.execute(args, user_id=user_id, mode=mode, row=row, bound_host_id=bound_host_id,
                                      bound_cwd=bound_cwd, gate=gate, on_started=on_started, on_output=on_output)
    if row is None:
        alias, host_id, root, windows = "", 0, "", False
        context = {"host": "", "cwd": "", "project_root": "", "platform": "posix"}
        if on_started:
            on_started({"name": name, "status": "running", **context})
        try:
            text, rec = await _monitor(user_id, host_id, alias, args, root, windows=windows, run_id=run_id, thread_id=thread_id, on_started=on_started)
        except WorkspaceError as exc:
            extra = dict(getattr(exc, "extra", None) or {})
            return exc.detail, _error_rec(name, exc.detail, host=alias, extra=extra)
        rec.setdefault("host", "")
        rec.setdefault("cwd", "")
        return text, rec
    _call_host.set(row)
    alias = _row_alias(row)
    host_id = _row_id(row)
    root = host_root(row, bound_host_id, bound_cwd)
    windows = _is_windows_row(row)
    context = {"host": alias, "cwd": root, "project_root": root, "platform": "windows" if windows else "posix"}
    hint = ""
    if name in project_roots.WRITE_TOOLS and args.get("project_root") not in (None, ""):
        hint = project_roots.checked_hint(args["project_root"], args.get("path"), root, windows)
        if not hint:
            detail = ("project_root must be a project folder within the working directory containing path. "
                      "It does not change where the file is written. Use e.g. project_root='repo', "
                      "path='repo/src/main.py', or omit project_root. Nothing was written.")
            return detail, _error_rec(name, detail, host=alias, kind="invalid_arguments")
    if on_started:
        on_started({"name": name, "status": "running", **context})
    # Read-only projects only gate tools that change something. One read of
    # the modes decides the root and every path a command names, in memory.
    scope = await asyncio.to_thread(hosts.permission_scope, user_id, host_id, mode=mode) if writes else None
    if writes and await _reaches_read_only(user_id, host_id, scope, [root or "~"], windows):
        detail = "project is read-only"
        return detail, _error_rec(name, detail, host=alias, kind="not_allowed")
    from . import secret_guard, secret_scan

    # The tool door (app/secret_guard.py): stand-ins the model wrote become
    # the real values here, before the denylist and the permission review, so
    # both judge the command that will run. The user's card shows it as the
    # model wrote it, and a protected value in it always asks.
    masked_command = str(args.get("command") or "") if name in ("run_terminal_command", "monitor") else None
    refusal = await asyncio.to_thread(secret_guard.restore_tool_args, user_id, name, args)
    if refusal:
        return refusal, _error_rec(name, refusal, host=alias, kind="invalid_arguments")
    # Environment secrets the call asks for by name: checked here, allowed by
    # their owner below, and read only when the command starts.
    env_names: list[str] = []
    if name in ("run_terminal_command", "monitor") and args.get("env"):
        env_names, refusal = await asyncio.to_thread(secret_guard.env_request, user_id, args["env"])
        if not refusal and await _is_agent(user_id, host_id) and await _agent_version(user_id, host_id) < CONNECTOR_ENV_VERSION:
            refusal = ("[Fuse] Not run: environment secrets need connector "
                       f"{'.'.join(map(str, CONNECTOR_ENV_VERSION))} or newer on {alias}. It updates itself when idle.")
        if refusal:
            return refusal, _error_rec(name, refusal, host=alias, kind="invalid_arguments")
        args["env"] = env_names
    if writes or name == "grep" or (name == "read_file" and secret_scan.is_env_name(str(args.get("path") or ""))):
        secret_scan.mark_dirty(user_id, host_id)
    deny_reason = ""
    privileged = False
    if name in ("run_terminal_command", "monitor"):
        command = str(args.get("command") or "")
        too_long = _command_too_long(command.strip() if name == "monitor" else command)
        if too_long:
            return too_long, _error_rec(name, too_long, host=alias)
        deny_reason = denied(command, windows=windows) or ""
        if not deny_reason and gate is not None:
            deny_reason = names_denied(command, windows=windows) or ""
    if deny_reason and gate is None:
        return deny_reason, _error_rec(name, deny_reason, host=alias)
    if deny_reason and privilege_only(str(args.get("command") or ""), windows=windows):
        deny_reason, privileged = PRIVILEGE_REASON, True
    if env_names:
        from . import permissions as permissions_mod

        verdict = await permissions_mod.review_env(
            gate, tool=name, names=env_names, command=masked_command or "",
            cwd=str(args.get("cwd") or root), host_alias=alias, host_id=host_id,
            description=str(args.get("description") or "")[:200])
        if not verdict.allowed:
            return verdict.detail, _error_rec(name, verdict.detail, host=alias, kind="permission_denied")
    if gate is not None:
        from . import permissions as permissions_mod

        verdict = await permissions_mod.review(
            tool=name, args=args, user_id=user_id, host_id=host_id, host_alias=alias,
            root=root, windows=windows, gate=gate, deny_reason=deny_reason, privileged=privileged,
            realpath=lambda paths: _realpaths(user_id, host_id, paths), masked_command=masked_command,
        )
        if not verdict.allowed:
            return verdict.detail, _error_rec(name, verdict.detail, host=alias, kind="permission_denied")
        if writes:
            # The review may have waited on the user: re-read the modes, which
            # can have changed meanwhile.
            scope = await asyncio.to_thread(hosts.permission_scope, user_id, host_id)
        if name in ("write_file", "search_replace") and verdict.resolved and await _reaches_read_only(
            user_id, host_id, scope, [verdict.resolved], windows
        ):
            detail = "project is read-only"
            return detail, _error_rec(name, detail, host=alias, kind="not_allowed")
        if verdict.root is not None:
            _relax_paths(args, root, windows, name)
            root = verdict.root
        promote_path = verdict.resolved if verdict.promotable else ""
    else:
        promote_path = ""
    if name in ("run_terminal_command", "monitor") and await _shell_reaches_read_only(
        user_id, host_id, scope, args, root, windows
    ):
        detail = "project is read-only"
        return detail, _error_rec(name, detail, host=alias, kind="not_allowed")
    env = await asyncio.to_thread(secret_guard.env_values, user_id, env_names) if env_names else {}
    if len(env) != len(env_names):
        detail = "[Fuse] Not run: an environment secret it asks for was deleted."
        return detail, _error_rec(name, detail, host=alias, kind="invalid_arguments")
    try:
        if name == "run_terminal_command":
            text, rec = await _shell(user_id, host_id, alias, args, root, windows=windows, run_id=run_id, thread_id=thread_id, on_started=on_started, on_output=on_output, env=env)
        elif name == "monitor":
            text, rec = await _monitor(user_id, host_id, alias, args, root, windows=windows, run_id=run_id, thread_id=thread_id, on_started=on_started, env=env)
        elif name == "read_file" and raw:
            text, rec = await _read_raw_result(user_id, host_id, alias, args, root, windows=windows)
        elif name == "read_file":
            text, rec = await _read(user_id, host_id, alias, args, root, windows=windows)
        elif name == "list_dir":
            text, rec = await _list(user_id, host_id, alias, args, root, windows=windows)
        elif name == "grep":
            text, rec = await _grep(user_id, host_id, alias, args, root, windows=windows, code=raw)
        elif name == "glob":
            text, rec = await _glob(user_id, host_id, alias, args, root, windows=windows, code=raw)
        elif name == "write_file":
            text, rec = await _write(user_id, host_id, alias, args, root, windows=windows)
        elif name == "search_replace":
            text, rec = await _replace(user_id, host_id, alias, args, root, windows=windows)
        else:
            return "Unknown tool.", _error_rec(name, "unknown tool", host=alias, kind="unknown_tool")
    except WorkspaceError as exc:
        extra = dict(getattr(exc, "extra", None) or {})
        return exc.detail, _error_rec(name, exc.detail, host=alias, extra=extra)
    except VaultLocked:
        return "vault locked", _error_rec(name, "vault locked", host=alias, kind="vault_locked")
    except Exception as exc:
        failure = _host_failure(exc)
        if failure:
            detail, kind = failure
            return detail, _error_rec(name, detail, host=alias, kind=kind)
        logger.exception("workspace %s failed", name)
        return "Tool failed.", _error_rec(
            name,
            "Tool failed.",
            host=alias,
            kind="internal_exception",
            extra={"exception": traceback.format_exc(limit=30)},
        )
    for key, value in context.items():
        rec.setdefault(key, value)
    if name == "read_file":
        rec.update(offset=_int_arg(args, "offset", 1, 1, 10_000_000), limit=_int_arg(args, "limit", _READ_DEFAULT_LIMIT, 1, _READ_MAX_LINES))
    if rec.get("status") == "error":
        rec.setdefault("kind", _error_kind(str(rec.get("error") or text or "")))
        rec.setdefault("host", alias)
    else:
        rec["host_id"] = int(host_id)
        rec.setdefault("cwd", root)
        rec.setdefault("host", alias)
        # Popped by chat_tools: only an in-scope write may bind the chat.
        rec["promote_path"] = promote_path
        if name in project_roots.WRITE_TOOLS:
            if promote_path:
                rec["promote_root"] = hint
                rec["promote_home"] = verdict.get("home", "")
            invalidate_agents_cache(user_id, host_id, rec.get("path") or "")
    return text, rec


async def read_text_file(path: str, *, host: str | None, user_id: int, bound_host_id=None, bound_cwd: str = "",
                         gate=None, max_chars: int) -> tuple[str, str]:
    """Whole text of a host file, for publishing it as an artifact: the same
    permission review as read_file, then raw pages to the end. Returns
    (text, "alias:path"); errors are WorkspaceError."""
    try:
        row = await asyncio.to_thread(resolve_host_row, user_id, host, bound_host_id)
    except VaultLocked:
        raise WorkspaceError("vault locked") from None
    alias, host_id = _row_alias(row), _row_id(row)
    root = host_root(row, bound_host_id, bound_cwd)
    windows = _is_windows_row(row)
    args = {"path": path}
    if gate is not None:
        from . import permissions as permissions_mod

        verdict = await permissions_mod.review(
            tool="read_file", args=args, user_id=user_id, host_id=host_id, host_alias=alias,
            root=root, windows=windows, gate=gate, realpath=lambda paths: _realpaths(user_id, host_id, paths),
        )
        if not verdict.allowed:
            raise WorkspaceError(verdict.detail)
        if verdict.root is not None:
            _relax_paths(args, root, windows, "read_file")
            root = verdict.root
    try:
        with host_scope(row):
            body, rec = await _read_raw(user_id, host_id, alias, args, root, windows=windows, max_chars=max_chars)
    except VaultLocked:
        raise WorkspaceError("vault locked") from None
    if len(body) > max_chars:
        raise WorkspaceError(f"file is too large to publish (max {max_chars} bytes)")
    return body, f"{alias}:{rec.get('path') or path}"


async def read_env_files(user_id, host_id, root: str, *, pick, depth: int, max_chars: int,
                         known: list[str] | None = None) -> tuple[str, list[tuple[str, str]]]:
    """(host alias, [(path under root, text)]) for the files pick() chooses
    from the folder's listing (app/secret_scan.py picks env files only), or
    for `known` paths without listing again. The text is for Fuse's own scan:
    it never goes to a model."""
    row = await asyncio.to_thread(hosts.host_row, user_id, host_id)
    if row is None:
        raise WorkspaceError("unknown host")
    alias, windows = _row_alias(row), _is_windows_row(row)
    slots = asyncio.Semaphore(4)

    async def read(name):
        try:
            async with slots:
                body, _ = await _read_raw(user_id, host_id, alias, {"path": name}, root, windows=windows, max_chars=max_chars)
        except (WorkspaceError, VaultLocked):
            return None
        return (name.replace("\\", "/"), body) if len(body) <= max_chars else None

    with host_scope(row):
        if known is None:
            names, _more = await _list_tree(user_id, host_id, root, depth, windows=windows)
            known = pick(names)
        async with asyncio.TaskGroup() as group:
            reads = [group.create_task(read(name)) for name in known]
    return alias, [task.result() for task in reads if task.result() is not None]


# Line-read refusals that a byte read can still answer as text.
_TEXT_FALLBACK = ("not utf-8", "read frame", "read byte limit")


async def _read_raw_result(user_id, host_id, alias, args, root, *, windows: bool):
    if _image_args(args):
        path = _confine(str(args.get("path") or ""), root, windows=windows)
        image = await _image_read(user_id, host_id, alias, path, args, probe=True)
        if image is not None:
            return image
    body, page = await _read_raw(user_id, host_id, alias, args, root, windows=windows, max_chars=_RAW_READ_MAX)
    if len(body) > _RAW_READ_MAX:
        raise WorkspaceError(f"file is larger than {_RAW_READ_MAX} characters; pass offset and limit to read part of it")
    return _label(alias, body), {"name": "read_file", "status": "done", "host": alias,
                                 "path": page.get("path") or args.get("path"), "preview": body[:800],
                                 **({"read_fallback": True} if page.get("read_fallback") else {})}


async def _read_raw(user_id, host_id, alias, args, root, *, windows: bool, max_chars: int) -> tuple[str, dict]:
    """A file's text without line numbers or host label: the offset/limit
    window when limit is given, else everything from offset in raw pages.
    Stops once the text passes max_chars; the caller refuses an oversize body."""
    offset = _int_arg(args, "offset", 1, 1, 10_000_000)
    limited = args.get("limit") is not None
    left = _int_arg(args, "limit", _READ_MAX_LINES, 1, _READ_MAX_LINES) if limited else None
    body, rec = "", {}
    page_limit = left or _READ_MAX_LINES
    while len(body) <= max_chars:
        try:
            labeled, rec = await _read(
                user_id, host_id, alias, {"path": args["path"], "offset": offset, "limit": page_limit}, root,
                windows=windows, max_chars=max_chars + 1, raw=True, continuation=rec.get("continuation"),
            )
        except WorkspaceError as exc:
            # A file of exactly N full pages: the page after it is EOF.
            if body and "beyond the end of the file" in str(exc):
                break
            if not any(word in exc.detail.lower() for word in _TEXT_FALLBACK):
                raise
            # Text a line read refuses (bytes that are not UTF-8, a line over the read frame): the whole file's
            # bytes, decoded here. shortcut: one more whole read (up to 20 MiB) per fallback; page it if logs grow past that.
            path = _confine(str(args.get("path") or ""), root, windows=windows)
            text = await _image_read(user_id, host_id, alias, path, {}, text_only=True)
            lines = text.split("\n")
            if not lines[-1]:
                lines.pop()
            if offset > 1 and offset > len(lines):
                if body:
                    break
                raise WorkspaceError(f"offset {offset} is beyond the end of the file") from None
            end = min(len(lines), offset - 1 + left) if left else len(lines)
            rest = "\n".join(lines[offset - 1:end])
            if end < len(lines) or text.endswith("\n"):
                rest += "\n"
            body += ("\n" if body and rest and not body.endswith("\n") else "") + rest
            rec = {"name": "read_file", "status": "done", "host": alias, "path": path, "read_fallback": True}
            break
        chunk = unlabel_host(alias, labeled)
        if body and chunk and not body.endswith("\n"):
            body += "\n"
        body += chunk
        next_offset = rec.get("next_offset") if isinstance(rec, dict) else None
        if next_offset is None:
            break
        page_limit = rec.get("page_limit", page_limit)
        if limited:
            left -= next_offset - offset
            if left <= 0:
                break
            page_limit = min(left, page_limit)
        offset = next_offset
    return body, rec


async def _shell_reaches_read_only(user_id, host_id, scope, args: dict, root: str, windows: bool) -> bool:
    """A shell command whose cwd or any named path lies in a read-only project
    (the working root itself is checked before the gate). scope is
    hosts.permission_scope() for the call's host. A command whose paths
    cannot be listed (sh -c '...') is judged by every spelling of a read-only
    project in its text."""
    from .permissions import _resolve_for_scope, extract_shell_paths

    command = str(args.get("command") or "")
    if not command.strip():
        return False
    try:
        cwd = _shell_cwd(args, root, windows=windows)
    except WorkspaceError:
        return False  # the shell refuses the cwd itself
    paths = extract_shell_paths(command, cwd, windows)
    targets = [_resolve_for_scope(t, cwd, windows) for t in [cwd] + [path for path, _ in paths or []]]
    return await _reaches_read_only(user_id, host_id, scope, targets, windows, command if paths is None else "")


async def _reaches_read_only(user_id, host_id, scope, paths: list[str], windows: bool, opaque: str = "") -> bool:
    """Whether any path lies in a read-only project. Paths are judged as
    written and, on POSIX hosts, where the host resolves them, so //srv/docs,
    ~/docs and a symlink all reach the project /srv/docs (or ~/docs). opaque
    is the text of a command whose paths could not be listed: any spelling of
    a read-only project in it counts."""
    if scope is None:
        return False
    mode, read_only = scope
    if any(hosts.permission_in(scope, path) == "read_only" for path in paths):
        return True
    if mode == "read_only" or not read_only:
        return False
    spellings = {p for p in read_only if p}
    if not windows:
        reals = await _realpaths(user_id, host_id, ["~", *paths, *read_only])
        home, real_paths, real_ro = reals[0], reals[1:1 + len(paths)], [r for r in reals[1 + len(paths):] if r]
        wide = (mode, tuple(read_only) + tuple(real_ro))
        if any(real and hosts.permission_in(wide, real) == "read_only" for real in real_paths):
            return True
        spellings.update(real_ro)
        if home and home != "/":
            spellings.update("~" + r[len(home):] for r in real_ro if r == home or r.startswith(home + "/"))
    if not opaque:
        return False
    text = opaque.replace("${HOME}", "~").replace("$HOME", "~")
    text = re.sub(r"/(?:\./)+", "/", re.sub(r"/{2,}", "/", text))
    for spelling in spellings:
        norm = spelling.rstrip("/\\") or spelling
        if re.search(r"(?<![\w.~$-])" + re.escape(norm) + r"(?![\w.-])", text, flags=re.I if windows else 0):
            return True
    return False


def _shell_cwd(args: dict, root: str, *, windows: bool = False) -> str:
    from .permissions import expand_temp

    raw = expand_temp(str(args.get("cwd") or ""), windows)
    if raw == "$HOME" or raw.startswith(("$HOME/", "$HOME\\")):
        raw = "~" + raw[5:]
    elif raw.startswith("%USERPROFILE%") or (windows and raw[:13].lower() == "%userprofile%"):
        raw = "~" + raw[13:]
    if raw:
        return _confine(raw, root, windows=windows)
    if root:
        return root
    return "~"


# Cap for a best-effort remote kill: the script itself waits 2s between TERM
# and KILL, and the supervisor's grace window for a command result is 12s.
_KILL_CONFIRM_TIMEOUT_S = 8.0


def _ssh_kill_confirm_script(token: str) -> str:
    """Kill script whose exit status is the proof: _ssh_kill_script always
    exits 0. Exit 0 means the TERM reached the process group the job script
    recorded (the only group a kill may ever target)."""
    return (
        f'f="{_PGID_DIR}/{token}"; pg=$(tr -dc 0-9 < "$f" 2>/dev/null); ok=1; '
        'if [ -z "$pg" ] || [ "$pg" -le 1 ] || ! kill -TERM -- -"$pg" 2>/dev/null; then ok=0; fi; '
        'if [ "$ok" -eq 1 ]; then sleep 2; kill -KILL -- -"$pg" 2>/dev/null; fi; '
        'rm -f "$f"; exit $((1 - ok))'
    )


async def _remote_group_kill(user_id, host_id, token: str) -> bool:
    """Kill the recorded process group from a second session and report
    whether the signal provably reached it. Closing the SSH channel signals
    only the top shell; children (make, test runners, servers) survive.
    True mirrors the connector's termination_confirmed: the kill path
    covered the tree, not just the transport."""
    from . import ssh_pool

    conn = await ssh_pool.connection(user_id, host_id)
    result = await _ssh_capped_run(conn, "bash -c " + shlex.quote(_ssh_kill_confirm_script(token)),
                                   _KILL_CONFIRM_TIMEOUT_S)
    return result.exit_status == 0


async def _host_fields(user_id, host_id):
    """auth_type and agent_version of a host: the call's own row when it is
    that host, else one read."""
    row = _call_host.get()
    if row is not None and int(row["id"]) == int(host_id) and int(_row_get(row, "user_id", 0)) == int(user_id):
        return row
    from . import db

    return await asyncio.to_thread(
        db.fetchone, "SELECT id, user_id, auth_type, agent_version, agent_os FROM user_hosts WHERE id=? AND user_id=?", (host_id, user_id))


async def _is_agent(user_id, host_id) -> bool:
    row = await _host_fields(user_id, host_id)
    return bool(row) and row["auth_type"] == "agent"


# Connector protocol features by first version: multi-edit replace, native
# grep context/output modes, native glob sort (Windows), and the write/replace
# hardening (hard links, in-place fallback, owner, parents).
CONNECTOR_FEATURES_VERSION = (1, 4, 0)
# First connector that takes "env" on exec: an older one would run the
# command without it.
CONNECTOR_ENV_VERSION = (1, 10, 0)
CONNECTOR_FILE_VERSION = (1, 19, 0)


def _parse_version(text: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", str(text or ""))[:3]
    return tuple(int(p) for p in parts) + (0,) * (3 - len(parts)) if parts else (0, 0, 0)


def _file_protocol(user_id, host_id) -> bool:
    from . import agent_hub

    return _parse_version(agent_hub.connector_version(user_id, host_id)) >= CONNECTOR_FILE_VERSION


async def _agent_version(user_id, host_id) -> tuple[int, ...]:
    row = await _host_fields(user_id, host_id)
    return _parse_version(row["agent_version"] if row else "")


async def _connector_supports(user_id, host_id, feature: str) -> bool:
    return await _agent_version(user_id, host_id) >= CONNECTOR_FEATURES_VERSION


async def _outdated_connector(user_id, host_id, feature: str) -> WorkspaceError:
    have = ".".join(str(n) for n in (await _agent_version(user_id, host_id))) or "unknown"
    need = ".".join(str(n) for n in CONNECTOR_FEATURES_VERSION)
    return WorkspaceError(
        f"{feature} needs connector {need} or newer; this host runs {have}. The connector updates "
        "itself when idle; until then, use the single-call form"
    )


async def _agent_call(user_id, host_id, op: str, args: dict, seconds: int = 30, on_chunk=None, *, enrich: bool = True) -> dict:
    from . import agent_hub

    try:
        data = await agent_hub.call(user_id, host_id, op, args, timeout=seconds, on_chunk=on_chunk)
    except agent_hub.AgentError as exc:
        raise WorkspaceError(exc.detail) from exc
    return _enrich_agent_data(data, op=op) if enrich else data


def _host_failure(exc: BaseException) -> tuple[str, str] | None:
    """(detail, kind) for a failure reaching the host itself (vault, host
    trust, SSH auth/key, network); None for anything else, which is a Fuse bug."""
    import asyncssh

    if isinstance(exc, HostError):  # SshError, _require_dek's vault-locked 401, ...
        return exc.detail, "vault_locked" if exc.status_code == 401 else "upstream_error"
    if isinstance(exc, (asyncssh.Error, OSError)):  # OSError: TimeoutError, refused/reset
        reason = getattr(exc, "reason", "") or str(exc) or type(exc).__name__
        return f"SSH connection failed: {reason}"[:400], "upstream_error"
    return None


def _shell_path_arg(path: str) -> str:
    # Bare ~ expands even when HOME is unset (the shell asks the passwd db).
    if path == "~":
        return "~"
    if path.startswith("~/"):
        rest = path[2:]
        return "~/" + shlex.quote(rest) if rest else "~/"
    return shlex.quote(path)


# readlink -m for Windows PowerShell 5.1: the absolute path is normalized the
# way Win32 does (.., / and trailing dots, lexically), then walked left to
# right; a symlink or junction replaces the prefix with its target (relative
# symlinks against their parent, 40 hops at most) and the first missing
# component ends the walk with the rest appended verbatim. Anything else
# (another reparse type, a volume GUID or device target, ~name, an error)
# prints an empty line: unresolved. Paths arrive as base64 UTF-8 data.
_WIN_REALPATH_PS = r"""& {
$fuseHome = $env:USERPROFILE
function Resolve-FuseReal([string]$p) {
    if ($p -eq '~') { $p = $fuseHome } elseif ($p -match '^~[\\/]') { $p = $fuseHome + '\' + $p.Substring(2) }
    $hops = 0
    try {
        :walk while ($true) {
            if ($p -notmatch '^(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/?.])') { return $null }
            $p = [IO.Path]::GetFullPath($p)
            if ($p -match '^[A-Za-z]:\\') { $root = $p.Substring(0, 2) }
            elseif ($p -match '^\\\\[^\\?.][^\\]*\\[^\\]+') { $root = $Matches[0] }
            else { return $null }
            $parts = @($p.Substring($root.Length).Split('\') | Where-Object { $_ })
            $cur = $root
            for ($i = 0; $i -lt $parts.Count; $i++) {
                $next = $cur + '\' + $parts[$i]
                try { $attr = [IO.File]::GetAttributes($next) } catch {
                    $e = $_.Exception
                    while ($e.InnerException) { $e = $e.InnerException }
                    if ($e -is [IO.FileNotFoundException] -or $e -is [IO.DirectoryNotFoundException]) {
                        return $cur + '\' + ($parts[$i..($parts.Count - 1)] -join '\')
                    }
                    return $null
                }
                if ($attr -band [IO.FileAttributes]::ReparsePoint) {
                    $hops++
                    if ($hops -gt 40) { return $null }
                    $item = Get-Item -LiteralPath $next -Force -ErrorAction Stop
                    $type = [string]$item.LinkType
                    if ($type -ne 'SymbolicLink' -and $type -ne 'Junction') { return $null }
                    $t = [string](@($item.Target)[0])
                    $t = $t -replace '^(?:\\\\\?\\|\\\?\?\\)(?=[A-Za-z]:\\)', '' -replace '^(?:\\\\\?\\|\\\?\?\\)UNC\\', '\\'
                    if ($t -match '^(?:[A-Za-z]:\\|\\\\[^\\?.])') { $p = $t }
                    elseif ($type -eq 'SymbolicLink' -and $t -and $t -notmatch '^[\\/]|^[A-Za-z]:') { $p = $cur + '\' + $t }
                    else { return $null }
                    if ($i + 1 -lt $parts.Count) { $p = $p + '\' + ($parts[($i + 1)..($parts.Count - 1)] -join '\') }
                    continue walk
                }
                $cur = $next
            }
            if ($parts.Count) { return $cur }
            return $cur + '\'
        }
    } catch { return $null }
}
$out = @('__MARKER__')
foreach ($b in @(__PATHS__)) {
    try { $r = [string](Resolve-FuseReal ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b)))) } catch { $r = '' }
    if ($r -match '[\r\n]') { $r = '' }
    $out += $r
}
[Console]::Out.Write(($out -join "`n") + "`n")
[Console]::Out.Flush()
}
"""


async def _realpaths(user_id, host_id, paths: list[str]) -> list[str | None]:
    """Where each path really points on the host (symlinks followed), one
    round trip; None where it cannot be resolved. Never raises."""
    from .permissions import expand_temp

    valid = [p for p in paths if "\r" not in p and "\n" not in p]
    if not valid:
        return [None] * len(paths)
    marker = "__fuse_realpath__"
    script = f"printf '%s\\n' {marker}; " + "; ".join(
        # -m resolves through missing components (a write's new dirs) so a
        # symlinked parent is still followed; -f where -m is unsupported.
        # Preserve trailing newlines until the resolved name has been checked.
        f'r=$(readlink -m -- {_shell_path_arg(p)} 2>/dev/null || readlink -f -- {_shell_path_arg(p)} 2>/dev/null; printf .); '
        'r=${r%.}; r=${r%$\'\\n\'}; '
        'case "$r" in *$\'\\r\'*|*$\'\\n\'*) r=;; esac; printf "%s\\n" "$r"'
        for p in valid
    )
    try:
        row = await _host_fields(user_id, host_id)
        if row and _is_windows_row(row):
            data = ",".join(
                "'" + base64.b64encode(expand_temp(p, True).encode("utf-8")).decode("ascii") + "'" for p in valid)
            script = _WIN_REALPATH_PS.replace("__MARKER__", marker).replace("__PATHS__", data)
        with host_scope(row):
            res = await _run_remote(user_id, host_id, script, "", 10, rate=False, login=False)
        out = str(res.stdout or "").replace("\r\n", "\n")
        # Login shells may print banners first; only what follows the marker counts.
        lines = out.split(marker + "\n", 1)[1].split("\n") if marker + "\n" in out else []
    except Exception:
        return [None] * len(paths)
    if len(lines) != len(valid) + 1 or lines[-1]:
        return [None] * len(paths)
    resolved = iter(line if line and "\r" not in line else None for line in lines[:-1])
    return [None if "\r" in p or "\n" in p else next(resolved) for p in paths]


async def _run_remote(user_id, host_id, command: str, cwd: str, seconds: int, *, rate: bool = True, login: bool = True):
    """Short synchronous exec used by internal helpers (browse fallback etc.).
    rate=False for Fuse's own bookkeeping, which must not spend the model's
    per-host exec budget. login=False skips the login profile on SSH (a
    helper that needs only coreutils need not pay for nvm/conda startup)."""
    if await _is_agent(user_id, host_id):
        if rate:
            _rate_ok(user_id, host_id)
        data = await _agent_call(
            user_id,
            host_id,
            "exec",
            {"cwd": _agent_cwd(cwd), "cmd": command, "timeout_ms": int(seconds * 1000)},
            seconds + 2,
        )
        return _AgentExec(data)
    from . import ssh_pool

    if rate:
        _rate_ok(user_id, host_id)
    conn = await ssh_pool.connection(user_id, host_id)
    shell = "bash -lc " if login else "bash --noprofile --norc -c "
    result = await _ssh_capped_run(conn, shell + shlex.quote(_ssh_job_script(cwd, command)), seconds)
    if result.timed_out:
        raise WorkspaceError("command timed out")
    return result


class _CappedSSHResult(NamedTuple):
    stdout: str
    stderr: str
    exit_status: int | None
    timed_out: bool
    stdout_clipped: bool


async def _ssh_capped_run(conn, command: str, seconds: float) -> _CappedSSHResult:
    proc = None
    buffers = [bytearray(), bytearray()]
    stdout_clipped = False

    # Drain both streams without wait()/communicate() buffering their output.
    async def drain(stream, index):
        nonlocal stdout_clipped
        kept = buffers[index]
        while chunk := await stream.read(65536):
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8", "replace")
            room = _SSH_OUT_MAX - len(kept)
            if index == 0 and len(chunk) > room:
                stdout_clipped = True
            kept.extend(chunk[:room])

    timed_out = False
    try:
        async with asyncio.timeout(seconds):
            proc = await conn.create_process(command)
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(drain(proc.stdout, 0))
                tasks.create_task(drain(proc.stderr, 1))
            await proc.wait_closed()
    except TimeoutError:
        timed_out = True
    finally:
        if proc is not None:
            if timed_out or proc.exit_status in (None, -1):
                with contextlib.suppress(Exception):
                    proc.kill()
            _close_channel(proc)
    return _CappedSSHResult(*(_as_text(bytes(buf)) for buf in buffers),
                            124 if timed_out else proc.exit_status, timed_out, stdout_clipped)


async def _agent_exec_stream(user_id, host_id, sink, payload: dict, on_chunk, attach) -> dict:
    """The result of a command under its job's own id: sent now, or (attach)
    sent by an earlier Fuse process and still on the connector."""
    from . import agent_hub

    job_id = getattr(sink, "job_id", None)
    try:
        if attach is not None:
            return await agent_hub.attach(user_id, host_id, job_id, on_chunk, sink.attached)
        return await agent_hub.call(user_id, host_id, "exec_stream", payload, timeout=payload["timeout_ms"] / 1000 + 10,
                                    on_chunk=on_chunk, **({"job_id": job_id} if job_id else {}))
    except agent_hub.AgentError as exc:
        raise WorkspaceError(exc.detail) from exc


def attach_runner(row: dict, state: dict):
    """The runner of a command or monitor an earlier Fuse process started on a
    connector (command_jobs.recover): waits for it and never sends it again."""
    make = _make_monitor_agent_runner if row["kind"] == "monitor" else _make_agent_runner
    return make(row["user_id"], row["host_id"], row["command"], row["cwd"], int(row["timeout_ms"]),
                attach={"out": str(row["out"] or ""), "err": state["stderr"], "err_len": state["stderr_len"]})


def _make_agent_runner(user_id, host_id, command: str, cwd: str, timeout_ms: int, env: dict | None = None, attach: dict | None = None):
    from . import agent_hub, command_jobs

    async def runner(sink) -> _ExecResult:
        if attach is None:
            _rate_ok(user_id, host_id)
        incomplete = getattr(sink, "incomplete", lambda value=True: None)
        incomplete()  # completeness is re-checked against the final result
        # The runner owns the kill. A moved command is killed at the foreground
        # timeout plus the 30 minutes it is given from the move; the supervisor
        # cuts that short if the move happens late.
        kill_ms = int(timeout_ms)
        payload = {"cwd": _agent_cwd(cwd), "cmd": command, "timeout_ms": kill_ms, **({"env": env} if env else {})}
        err_parts: list[str] = []
        streamed = {"out": False, "nl": True, "err_len": 0}
        if attach is not None:
            err_parts = [attach["err"]] if attach["err"] else []
            streamed = {"out": bool(attach["out"]), "nl": attach["out"][-1:] in ("", "\n"), "err_len": attach["err_len"]}
        err_live = getattr(sink, "err_live", None)

        def on_chunk(stream: str, data: str) -> None:
            # exec_stream: stdout is sunk live so a running job can be peeked
            # and a deadline kill keeps the output already delivered. stderr is
            # buffered locally; the final result merges it like the plain path.
            if not data:
                return
            if stream == "err":
                # Bounded: a chatty stderr must not grow server memory until exit.
                room = _SSH_OUT_MAX - streamed["err_len"]
                if room > 0:
                    err_parts.append(data[:room])
                if room >= 0 and len(data) > room:
                    err_parts.append("\n[stderr truncated]\n")
                streamed["err_len"] += len(data)
                if err_live is not None:
                    err_live(data)
            else:
                streamed["out"] = True
                streamed["nl"] = data.endswith("\n")
                sink(data)

        try:
            data = await _agent_exec_stream(user_id, host_id, sink, payload, on_chunk, attach)
        except agent_hub.Released:
            sink.keep_stderr("".join(err_parts), streamed["err_len"])
            raise
        except asyncio.CancelledError:
            # Stopped (kill, background limit): keep the stderr held back so far.
            if err_parts:
                sink(("" if streamed["nl"] or not streamed["out"] else "\n") + "[stderr]\n" + "".join(err_parts))
            raise
        if not data.get("ok") and str(data.get("error") or "").strip() == "unknown op":
            # Pre-exec_stream connector: buffered result only, no live chunks.
            data = await _agent_call(user_id, host_id, "exec", payload, kill_ms / 1000 + 10, enrich=False)
        res = _AgentExec(data)
        # A streamed result's err carries only the connector's own notes (clip
        # marker, signal death): append them to the streamed stderr, never
        # in place of it.
        err = "".join(err_parts)
        if res.stderr and res.stderr != err:
            err += ("" if not err or err.endswith("\n") else "\n") + res.stderr
        if res.stdout or not streamed["out"]:
            # Buffered result (or a stream that produced nothing): merge as before.
            sink(_agent_job_output(res.stdout or "", err))
        elif err:
            sink(("" if streamed["nl"] else "\n") + "[stderr]\n" + err)
        incomplete(streamed["err_len"] > _SSH_OUT_MAX or not _agent_output_complete(data))
        if _agent_timed_out(data):
            # Connectors flag deadline kills so a killed command is not
            # misreported as a completed exit-1 run (parity with SSH).
            raise command_jobs.CommandTimedOut(termination_confirmed=data.get("termination_confirmed") is True)
        failure = _agent_exec_failure(data)
        if failure and not (streamed["out"] or err_parts):
            raise WorkspaceError("connector could not execute command: " + failure)
        return _ExecResult(res.exit_status, "")

    runner.connector = True
    return runner


def _close_channel(proc) -> None:
    """Close an exec channel whose output nobody reads any more. Unread output
    fills the receive window, so the server can never finish and close it:
    the channel would stay open and keep its pooled connection from ever
    being reaped as idle. Idempotent once the process has exited."""
    with contextlib.suppress(Exception):
        proc.close()


async def _start_ssh_process(user_id, host_id, script: str, env: dict | None = None):
    """Connect and start `script`. A failure here means the command never
    ran: report it as such, never as the command's own deadline (an SSH
    connect timeout is a builtin TimeoutError, which the job supervisor reads
    as its execution deadline). env values go to the script's stdin, one a
    line in order (_ssh_job_script reads them): never in the command line."""
    from . import ssh_pool

    try:
        conn = await ssh_pool.connection(user_id, host_id)
        proc = await conn.create_process("bash -lc " + shlex.quote(script))
        if env:
            proc.stdin.write("".join(f"{value}\n" for value in env.values()))
        return proc
    except Exception as exc:
        failure = _host_failure(exc)
        if failure is None:
            raise
        raise WorkspaceError(f"command did not start: {failure[0]}") from exc


def _make_ssh_runner(user_id, host_id, command: str, cwd: str, timeout_ms: int, env: dict | None = None):
    """Streaming SSH exec: incremental sink, deadline kill, continued drain."""

    async def runner(sink) -> _ExecResult:
        from . import command_jobs

        _rate_ok(user_id, host_id)
        token = uuid4().hex
        proc = await _start_ssh_process(user_id, host_id, _ssh_job_script(cwd, command, token, env or ()), env)
        async def drain(reader):
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            while True:
                chunk = await reader.read(65_536)
                if not chunk:
                    final = decoder.decode(b"", final=True)
                    if final:
                        sink(final)
                    return
                text = chunk if isinstance(chunk, str) else decoder.decode(chunk)
                # Keep draining past the retained-tail cap so a verbose process
                # cannot block on a full pipe; _append_out retains only the
                # rolling tail, so the full chunk is always sunk.
                if text:
                    sink(text)

        readers = [r for r in (proc.stdout, proc.stderr) if r is not None]
        dtasks = [asyncio.create_task(drain(r)) for r in readers]
        try:
            async with asyncio.timeout(timeout_ms / 1000):
                await proc.wait()
                # Exit status can arrive before readers consume buffered EOF.
                await asyncio.gather(*dtasks)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                proc.kill()
            # Best-effort tree kill before the cancellation is reported; a
            # failure or a second cancellation never masks the raise.
            try:
                await asyncio.wait_for(_remote_group_kill(user_id, host_id, token), _KILL_CONFIRM_TIMEOUT_S)
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.debug("process-group kill for %s failed", token, exc_info=True)
            raise
        except TimeoutError:
            with contextlib.suppress(Exception):
                proc.kill()
            confirmed = False
            try:
                confirmed = await asyncio.wait_for(
                    _remote_group_kill(user_id, host_id, token), _KILL_CONFIRM_TIMEOUT_S
                )
            except Exception:
                logger.debug("process-group kill for %s failed", token, exc_info=True)
            # Confirmed only when the TERM provably reached the recorded
            # process group — never merely because the channel was dropped.
            raise command_jobs.CommandTimedOut(termination_confirmed=confirmed) from None
        finally:
            for dt in dtasks:
                dt.cancel()
            await asyncio.gather(*dtasks, return_exceptions=True)
            _close_channel(proc)
        code = proc.exit_status
        return _ExecResult(code, "")

    return runner


_TEMP_UNSAFE = "fuse-temp-unsafe:"


# Rights that let another account change a folder or what is in it: create
# files/folders, delete children, delete, change permissions, take ownership,
# GENERIC_ALL, GENERIC_WRITE (Write, Modify and FullControl all include some).
_WIN_WRITE_RIGHTS = 0x500D0046

# One round trip, Windows PowerShell 5.1: missing folders are created with a
# protected ACL (full control for SYSTEM, Administrators and this identity
# only, set at creation), then every folder from the Fuse temp base down must
# be a real folder (no reparse point) owned by one of those three and grant
# no write-type right to anyone else. Inherit-only ACEs grant nothing here.
_WIN_TEMP_MKDIR_PS = r"""& {
$ErrorActionPreference = 'Stop'
$dirs = @(__DIRS__)
$me = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$ok = @($me, 'S-1-5-18', 'S-1-5-32-544')
$sec = New-Object Security.AccessControl.DirectorySecurity
$sec.SetAccessRuleProtection($true, $false)
foreach ($s in $ok) {
    $sid = New-Object Security.Principal.SecurityIdentifier($s)
    $sec.AddAccessRule((New-Object Security.AccessControl.FileSystemAccessRule($sid, 'FullControl', 'ContainerInherit,ObjectInherit', 'None', 'Allow')))
}
foreach ($d in $dirs) {
    if (-not (Test-Path -LiteralPath $d)) { [void][IO.Directory]::CreateDirectory($d, $sec) }
    $bad = $true
    try {
        $item = Get-Item -LiteralPath $d -Force
        $acl = Get-Acl -LiteralPath $d
        $bad = -not $item.PSIsContainer -or ([int]($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -ne 0) -or
            ($ok -notcontains $acl.GetOwner([Security.Principal.SecurityIdentifier]).Value)
        foreach ($r in $acl.GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])) {
            if ($r.AccessControlType -eq 'Allow' -and [int]($r.PropagationFlags -band [Security.AccessControl.PropagationFlags]::InheritOnly) -eq 0 -and
                ($ok -notcontains $r.IdentityReference.Value) -and ([int64]$r.FileSystemRights -band __RIGHTS__) -ne 0) { $bad = $true }
        }
    } catch { $bad = $true }
    if ($bad) { Write-Output ('__UNSAFE__' + $d); return }
}
}"""


def _win_fuse_temp_dirs(path: str) -> list[str]:
    """The Fuse temp base (...\\Temp\\fuse) and each folder below it down to
    `path`, which in_fuse_temp(path, True) has accepted."""
    from .permissions import _WIN_TEMP_ABS, WIN_TEMP_HOME, expand_temp

    full = ntpath.normpath(expand_temp(str(path), True).replace("/", "\\"))
    low, home = full.lower(), WIN_TEMP_HOME.lower()
    cut = len(home) if low == home or low.startswith(home + "\\") else _WIN_TEMP_ABS.match(low).end()
    prefix, parts = full[:cut].rstrip("\\"), [p for p in full[cut:].split("\\") if p]
    return [prefix + "\\" + "\\".join(parts[:i + 1]) for i in range(len(parts))]


def _fuse_temp_mkdir_cmd(path: str, windows: bool) -> str:
    """mkdir -p for a folder in the Fuse temp dir. New folders are private
    (700; a protected ACL on Windows), and the Fuse temp base and every
    folder below it on the way to `path` must be a real directory of this
    account that no one else may write to, or another local user could swap
    files Fuse put there (prints _TEMP_UNSAFE and the folder). On POSIX /tmp
    is shared; the check ends at the first folder only this account may enter,
    and a folder a umask 002 shell made (775, this account's private group)
    loses its group write instead of being refused. On Windows %TEMP%\\fuse is
    rewritten to the profile's AppData\\Local\\Temp, private to its account, but
    an elevated connector runs as SYSTEM and C:\\Windows\\Temp (accepted as temp
    too) lets any user create folders."""
    if windows:
        dirs = ", ".join(f"({_ps_path_expr(d)})" for d in _win_fuse_temp_dirs(path))
        return (_WIN_TEMP_MKDIR_PS.replace("__DIRS__", dirs).replace("__RIGHTS__", hex(_WIN_WRITE_RIGHTS))
                .replace("__UNSAFE__", _TEMP_UNSAFE))
    parts = posixpath.normpath(path).split("/")[2:]  # "/tmp/fuse/a" -> fuse, a
    dirs = " ".join(shlex.quote("/tmp/" + "/".join(parts[:i + 1])) for i in range(len(parts)))
    # Past a folder of this account's with no group or other bits (no ACL "+"),
    # no one else can reach what is below it: folders that git or a umask 002
    # shell made group-writable there are no risk, so they are not checked.
    # `g` is set only when the primary group is the account's own (same name): no
    # one else could have written to a folder of that group, so g-w makes it safe.
    # A shared group, an ACL ("+") or world write is still refused.
    return (
        "umask 077\n"
        "u=$(id -u)\n"
        "p=0\n"
        "g=\n"
        'n=$(id -un 2>/dev/null) && [ "$n" = "$(id -gn 2>/dev/null)" ] && g=$(id -g)\n'
        f"for d in {dirs}; do\n"
        '  mkdir -- "$d" 2>/dev/null || :\n'
        '  [ "$p" = 1 ] && continue\n'
        '  set -- $(ls -ldn -- "$d" 2>/dev/null)\n'
        '  case "$1" in d????w??[!w]?|d????w??[!w]?.)\n'
        '    [ "$3" = "$u" ] && [ "$4" = "$g" ] && chmod g-w -- "$d" 2>/dev/null && set -- $(ls -ldn -- "$d" 2>/dev/null) ;;\n'
        '  esac\n'
        '  case "$1" in d????w*|d???????w*) ok=0 ;; d*) ok=1 ;; *) ok=0 ;; esac\n'
        f'  [ "$ok" = 1 ] && [ "$3" = "$u" ] || {{ echo "{_TEMP_UNSAFE}$d"; exit 3; }}\n'
        '  case "$1" in d???------|d???------.) p=1 ;; esac\n'
        "done\n"
    )


async def _make_fuse_temp_dir(user_id, host_id, path: str, *, windows: bool) -> bool:
    """Create `path` in the Fuse temp dir with _fuse_temp_mkdir_cmd. False
    when it could not be made; raises WorkspaceError when a folder on the way
    is not this account's own."""
    try:
        res = await _tool_exec(user_id, host_id, _fuse_temp_mkdir_cmd(path, windows), "~", 8)
    except Exception:
        logger.debug("could not create temp dir %s on host %s", path, host_id, exc_info=True)
        return False
    out = res.get("out") or ""
    if _TEMP_UNSAFE in out:
        bad = out.split(_TEMP_UNSAFE, 1)[1].split("\n", 1)[0].strip()
        raise WorkspaceError(
            f"refusing to use the Fuse temp dir: {bad} is not a directory owned by this account "
            "that only it can write to (another account may control it); remove or fix it, then retry"
        )
    return res.get("exit") == 0


async def _ensure_fuse_temp(user_id, host_id, cwd: str, *, windows: bool) -> None:
    """Create a command's cwd when it is in the Fuse temp dir, where the prompt
    sends scratch work (connectors fail a missing cwd before the command runs).

    Checked on every command, never remembered: a reboot or a temp cleaner
    empties it under a live chat. Best effort: if this fails, the command's
    own cwd error says why. A temp dir another account controls is refused.
    """
    from .permissions import in_fuse_temp

    if not in_fuse_temp(cwd, windows):
        return
    await _make_fuse_temp_dir(user_id, host_id, cwd, windows=windows)


_LIVE_OUTPUT_S = 0.5
_LIVE_OUTPUT_CHARS = 16_000


async def _stream_output(rec: dict, on_output) -> None:
    """Hands a foreground command's newest output to the chat while it runs,
    stdout then the connector's held-back stderr; the result replaces it."""
    seen = None
    while True:
        await asyncio.sleep(_LIVE_OUTPUT_S)
        out = str(rec.get("out") or "")
        err = str(rec.get("err_live") or "")
        state = (rec.get("out_chars"), rec.get("err_live_chars"))
        if state == seen or not (out or err):
            continue
        seen = state
        if err:
            out += ("" if not out or out.endswith("\n") else "\n") + "[stderr]\n" + err
        on_output({"output": out[-_LIVE_OUTPUT_CHARS:]})


async def _shell(user_id, host_id, alias, args, root, *, windows: bool = False, run_id: str = "", thread_id: int | None = None, on_started=None, on_output=None, env: dict | None = None):
    from . import command_jobs

    command = str(args.get("command") or "")
    if not command.strip():
        raise WorkspaceError("command is required: pass the shell command to run in `command`")
    if _command_too_long(command):
        raise WorkspaceError(_command_too_long(command))
    cwd = _shell_cwd(args, root, windows=windows)
    await _ensure_fuse_temp(user_id, host_id, cwd, windows=windows)
    background = _as_bool(args.get("background"))
    timeout_ms, wait_ms = _command_timeouts(args, background)
    if await _is_agent(user_id, host_id):
        runner = _make_agent_runner(user_id, host_id, _unbuffered(command, windows), cwd, timeout_ms, env)
    else:
        runner = _make_ssh_runner(user_id, host_id, command, cwd, timeout_ms, env)
    try:
        rec = await command_jobs.launch_async(
            user_id=user_id,
            host_id=host_id,
            host=alias,
            thread_id=thread_id,
            run_id=run_id or None,
            command=command,
            cwd=cwd,
            background=background,
            timeout_ms=timeout_ms,
            runner=runner,
            description=args.get("description") or "",
        )
    except ValueError as exc:
        raise WorkspaceError(str(exc)) from exc
    if on_started:
        _, trace = command_jobs.render(rec)
        # The job id is execution identity, never the tool-call event id.
        trace.pop("id", None)
        on_started(trace)
    if background:
        await command_jobs.hand_off(rec)
        return command_jobs.render(rec)
    live = asyncio.create_task(_stream_output(rec, on_output)) if on_output else None
    try:
        text, trace = await command_jobs.join(rec["id"], user_id, wait_ms / 1000, run_id=run_id or None)
    except asyncio.CancelledError:
        await command_jobs.kill_async(rec["id"], user_id)
        raise
    finally:
        if live:
            live.cancel()
    if trace.get("status") == "running":
        early = bool(trace.get("early_return"))
        # Moved, not killed: the background limit is 30 minutes from now, and
        # the result arrives on its own. A bare `sleep` stops instead: it was
        # only a wait, and an arrival is what it was waiting for.
        if _is_sleep_command(command):
            await command_jobs.kill_async(rec["id"], user_id)
            text, trace = command_jobs.render(rec)
            if early:
                from .run_inbox import EARLY_RETURN_NOTE

                text = f"Sleep stopped early. {EARLY_RETURN_NOTE}\n{text}"
            return text, trace
        command_jobs.arm_background(rec)
        if not await command_jobs.hand_off(rec):
            return command_jobs.render(rec)
        text, trace = command_jobs.render(rec)
        if early:
            moved = (
                "Background results arrived for you (delivered in the next message), so this "
                "command was moved to the background before its timeout. Its result arrives on "
                "its own when it exits; do not re-run it."
            )
        else:
            moved = (
                f"Command did not complete within its {wait_ms // 1000}s timeout "
                "and was moved to the background."
            )
        return f"{moved}\n{text}", trace
    # Completed inside the foreground wait: report it as the shell call itself
    # (join() renders both paths as get_command_output, which the dashboard
    # would display as a joined background job).
    return command_jobs.render(rec)


def _make_ws_runner(url: str, timeout_ms: int):
    async def runner(sink):
        import websockets

        async with asyncio.timeout(timeout_ms / 1000):
            try:
                sock = await _pinned_public_sock(url)
                handed_off = False
                try:
                    # sock pins the verified IP; the URI keeps the hostname,
                    # so SNI and Host survive the pinning.
                    async with websockets.connect(url, sock=sock, open_timeout=15, max_size=65_536) as ws:
                        handed_off = True
                        async for message in ws:
                            if isinstance(message, bytes):
                                text = message.decode("utf-8", "replace")
                            else:
                                text = str(message)
                            if text and not text.endswith("\n"):
                                text += "\n"
                            if text:
                                sink(text)
                finally:
                    # websockets owns (and closes) the socket once connected.
                    if not handed_off:
                        sock.close()
            except asyncio.CancelledError:
                # The monitor's own deadline: asyncio.timeout turns this into
                # TimeoutError outside this block.
                raise
            except TimeoutError:
                # Only the 15 s handshake (open_timeout) times out in here.
                raise WorkspaceError("websocket monitor could not connect: no handshake within 15s") from None
            except Exception as exc:
                raise WorkspaceError(f"websocket monitor failed: {exc}") from exc
        return _ExecResult(0, "")

    return runner


def _make_monitor_agent_runner(user_id, host_id, command: str, cwd: str, timeout_ms: int, env: dict | None = None, attach: dict | None = None):
    """Connector exec_stream: live stdout chunks become events; stderr is retained."""

    async def runner(sink) -> _ExecResult:
        from . import command_jobs

        if attach is None:
            _rate_ok(user_id, host_id)
        err_sink = getattr(sink, "err", None)
        incomplete = getattr(sink, "incomplete", lambda value=True: None)

        def on_chunk(stream: str, data: str) -> None:
            if not data:
                return
            if stream == "err":
                if err_sink is not None:
                    err_sink(data)
                return
            sink(data)

        payload = {"cwd": _agent_cwd(cwd), "cmd": command, "timeout_ms": int(timeout_ms), **({"env": env} if env else {})}
        data = await _agent_exec_stream(user_id, host_id, sink, payload, on_chunk, attach)
        res = _AgentExec(data)
        # The clip marker is the connector's note, not a line the command
        # printed: it must never match the pattern as an event.
        leftover_out = (res.stdout or "").replace("\n[fuse-agent: output truncated]\n", "")
        leftover_err = res.stderr or ""
        if leftover_out:
            sink(leftover_out if leftover_out.endswith("\n") else leftover_out + "\n")
        if leftover_err and err_sink is not None:
            err_sink(leftover_err)
        incomplete(not _agent_output_complete(data))
        if _agent_timed_out(data):
            raise command_jobs.CommandTimedOut(termination_confirmed=data.get("termination_confirmed") is True)
        failure = _agent_exec_failure(data)
        if failure:
            raise WorkspaceError("connector could not execute command: " + failure)
        return _ExecResult(res.exit_status, "")

    runner.connector = True
    return runner


def _make_monitor_ssh_runner(user_id, host_id, command: str, cwd: str, timeout_ms: int, env: dict | None = None):
    """SSH exec that tees stdout to the event sink and stderr to rec.err only."""

    async def runner(sink) -> _ExecResult:
        from . import command_jobs

        _rate_ok(user_id, host_id)
        token = uuid4().hex
        proc = await _start_ssh_process(user_id, host_id, _ssh_job_script(cwd, command, token, env or ()), env)
        err_sink = getattr(sink, "err", None)

        async def drain(reader, dest):
            decoder = codecs.getincrementaldecoder("utf-8")("replace")
            while True:
                chunk = await reader.read(65_536)
                if not chunk:
                    final = decoder.decode(b"", final=True)
                    if final and dest is not None:
                        dest(final)
                    return
                text = chunk if isinstance(chunk, str) else decoder.decode(chunk)
                if text and dest is not None:
                    dest(text)

        tasks = []
        if proc.stdout is not None:
            tasks.append(asyncio.create_task(drain(proc.stdout, sink)))
        if proc.stderr is not None:
            tasks.append(asyncio.create_task(drain(proc.stderr, err_sink)))
        try:
            async with asyncio.timeout(timeout_ms / 1000):
                await proc.wait()
                await asyncio.gather(*tasks)
        except asyncio.CancelledError:
            with contextlib.suppress(Exception):
                proc.kill()
            # Best-effort tree kill before the cancellation is reported; a
            # failure or a second cancellation never masks the raise.
            try:
                await asyncio.wait_for(_remote_group_kill(user_id, host_id, token), _KILL_CONFIRM_TIMEOUT_S)
            except asyncio.CancelledError:
                pass
            except Exception:
                logger.debug("process-group kill for %s failed", token, exc_info=True)
            raise
        except TimeoutError:
            with contextlib.suppress(Exception):
                proc.kill()
            confirmed = False
            try:
                confirmed = await asyncio.wait_for(
                    _remote_group_kill(user_id, host_id, token), _KILL_CONFIRM_TIMEOUT_S
                )
            except Exception:
                logger.debug("process-group kill for %s failed", token, exc_info=True)
            # Confirmed only when the TERM provably reached the recorded
            # process group — never merely because the channel was dropped.
            raise command_jobs.CommandTimedOut(termination_confirmed=confirmed) from None
        finally:
            for dt in tasks:
                dt.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            _close_channel(proc)
        return _ExecResult(proc.exit_status, "")

    return runner


async def _pinned_public_sock(url: str):
    """Pre-connected TCP socket pinned to a globally routable address for url.

    public_ws_url checked the DNS answers at validation time, but
    websockets.connect re-resolves, and a rebinding answer in that window
    would route the monitor to a private address. Resolve once here, require
    every answer globally routable, then connect to the pinned IP; the URI
    keeps its hostname, so TLS SNI and the Host header stay correct.
    """
    import ipaddress
    import socket
    from urllib.parse import urlparse

    from .search.ssrf import _is_global

    parsed = urlparse(url)
    host = parsed.hostname or ""
    port = parsed.port or (443 if parsed.scheme == "wss" else 80)
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    target = None
    for family, type_, proto, _canon, sockaddr in infos:
        addr = str(sockaddr[0]).split("%", 1)[0]
        ip = ipaddress.ip_address(addr)
        # The search door's rule: mapped, NAT64, 6to4 and IPv4-compatible
        # addresses are judged by the IPv4 address they reach.
        if not _is_global(ip):
            raise OSError(f"{host} resolves to the non-public address {addr}")
        if target is None:
            target = (family, type_, proto, sockaddr)
    if target is None:
        raise OSError(f"{host} does not resolve")
    family, type_, proto, sockaddr = target
    sock = socket.socket(family, type_, proto)
    sock.setblocking(False)
    try:
        await loop.sock_connect(sock, sockaddr)
    except BaseException:
        sock.close()
        raise
    return sock


async def _monitor(user_id, host_id, alias, args, root, *, windows: bool = False, run_id: str = "", thread_id: int | None = None, on_started=None, env: dict | None = None):
    from . import command_jobs, monitor as monitor_mod

    command = str(args.get("command") or "").strip()
    raw_url = str(args.get("url") or "").strip()
    url = await asyncio.to_thread(monitor_mod.public_ws_url, raw_url) if raw_url else ""
    if command and raw_url:
        raise WorkspaceError("pass command or url, not both")
    if not command and not raw_url:
        raise WorkspaceError("command or url is required")
    if raw_url and not url:
        raise WorkspaceError("url must be a public ws:// or wss:// address")
    if not str(args.get("description") or "").strip():
        raise WorkspaceError("description is required: say in a few words what you are monitoring (the user sees it instead of the command)")
    if command:
        if _command_too_long(command):
            raise WorkspaceError(_command_too_long(command))
    pattern = str(args.get("pattern") or "")
    try:
        monitor_mod.compile_pattern(pattern)
    except ValueError as exc:
        raise WorkspaceError(str(exc)) from exc
    cwd = _shell_cwd(args, root, windows=windows) if command else ""
    if cwd:
        await _ensure_fuse_temp(user_id, host_id, cwd, windows=windows)
    timeout_ms = monitor_mod.deadline_ms(args.get("timeout"))
    max_events = monitor_mod.max_events(args.get("max_events"))
    if url:
        runner = _make_ws_runner(url, timeout_ms)
    elif await _is_agent(user_id, host_id):
        runner = _make_monitor_agent_runner(user_id, host_id, _unbuffered(command, windows), cwd, timeout_ms, env)
    else:
        runner = _make_monitor_ssh_runner(user_id, host_id, command, cwd, timeout_ms, env)
    try:
        rec = await command_jobs.launch_async(
            user_id=user_id,
            host_id=host_id,
            host=alias,
            thread_id=thread_id,
            run_id=run_id or None,
            command=command,
            cwd=cwd,
            background=True,
            timeout_ms=timeout_ms,
            runner=runner,
            kind="monitor",
            url=url,
            pattern=pattern,
            max_events=max_events,
            description=args.get("description") or "",
        )
    except ValueError as exc:
        raise WorkspaceError(str(exc)) from exc
    if on_started:
        _, trace = command_jobs.render(rec, tool="monitor")
        trace.pop("id", None)
        on_started(trace)
    return command_jobs.render(rec, tool="monitor")


async def _job_output(user_id: int, args: dict, *, thread_id: int | None = None, run_id: str = "") -> tuple[str, dict]:
    from . import command_jobs

    job_id = str(args.get("id") or args.get("child_id") or "")
    # One wait covers a build. The old 30s/120s cap made the model re-poll.
    text, trace = await command_jobs.join(job_id, user_id, join_wait_s(args), thread_id=thread_id, run_id=run_id or None)
    if trace.pop("early_return", False):
        from .run_inbox import EARLY_RETURN_NOTE

        text = f"{EARLY_RETURN_NOTE}\n{text}"
    return text, trace


async def _job_kill(user_id: int, args: dict, *, thread_id: int | None = None) -> tuple[str, dict]:
    from . import command_jobs

    job_id = str(args.get("id") or args.get("child_id") or "")
    return await command_jobs.kill_async(job_id, user_id, thread_id=thread_id)


def _browse_view(path: str, parent: str, home: str, entries: list) -> dict:
    clean = []
    for item in entries[:400]:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "")
        if not name or name in (".", "..") or "/" in name or "\\" in name:
            continue
        kind = "dir" if item.get("kind") == "dir" else "file"
        clean.append({"name": name[:255], "kind": kind})
    if path != "/" and not parent:
        if "\\" in path and not path.startswith("/"):
            trimmed = path.rstrip("\\")
            parent = trimmed.rsplit("\\", 1)[0] if "\\" in trimmed else ""
            if len(parent) == 2 and parent[1] == ":":
                parent += "\\"
            elif parent.startswith("\\\\") and parent.count("\\") < 3:
                parent = ""  # \\server alone is no folder: a share root has no parent
        else:
            parent = path.rsplit("/", 1)[0] or "/"
            if path == "/":
                parent = ""
    return {
        "path": (path or "")[:400],
        "parent": (parent or "")[:400],
        "home": (home or "")[:400],
        "entries": clean,
    }


def _browse_from_ls(path: str, home: str, text: str) -> dict:
    entries = []
    for line in (text or "").splitlines():
        name = line.strip()
        if not name or name in (".", "..", "./", "../"):
            continue
        if name.endswith("/"):
            entries.append({"name": name[:-1], "kind": "dir"})
        else:
            entries.append({"name": name, "kind": "file"})
    parent = ""
    if path and path != "/":
        parent = path.rsplit("/", 1)[0] or "/"
    return _browse_view(path, parent, home, entries)


async def browse(user_id: int, host_id: int, path: str = "") -> dict:
    raw = path if isinstance(path, str) else ""
    if len(raw) > 400 or any(ord(ch) < 32 for ch in raw):
        raise WorkspaceError("invalid path")
    needle = raw.strip() or "~"
    row = await _host_fields(user_id, host_id)
    if row and row["auth_type"] == "agent":
        data = await _agent_call(user_id, host_id, "browse", {"path": needle}, 20)
        if data.get("ok") and (data.get("out") or "").lstrip().startswith("{"):
            try:
                payload = json.loads(data["out"])
            except json.JSONDecodeError as exc:
                raise WorkspaceError("browse failed") from exc
            if isinstance(payload, dict):
                return _browse_view(
                    str(payload.get("path") or needle),
                    str(payload.get("parent") or ""),
                    str(payload.get("home") or ""),
                    payload.get("entries") if isinstance(payload.get("entries"), list) else [],
                )
        err = (data.get("error") or "").lower()
        if "unknown" not in err and not data.get("ok"):
            raise _agent_error(data, "browse failed")
        if _is_windows_row(row):
            raise _agent_error(data, "browse failed")
        listing = await _agent_call(
            user_id,
            host_id,
            "exec",
            {"cwd": needle, "cmd": "pwd; ls -1p", "timeout_ms": 15000},
            18,
        )
        # As on SSH below: a failed ls is an error, not an empty directory.
        if not listing.get("ok") or listing.get("exit") not in (0, None) or not (listing.get("out") or "").strip():
            raise _agent_error(listing, "browse failed")
        lines = (listing.get("out") or "").splitlines()
        cwd = lines[0].strip() if lines else needle
        return _browse_from_ls(cwd, "", "\n".join(lines[1:]))
    from . import ssh_pool

    try:
        conn = await ssh_pool.connection(user_id, host_id)
        script = _ssh_tool_script(needle, "pwd && ls -1p")
        result = await _ssh_capped_run(conn, f"bash -lc {shlex.quote(script)}", 20)
    except VaultLocked as exc:
        raise WorkspaceError("vault locked") from exc
    except WorkspaceError:
        raise
    except Exception as exc:
        failure = _host_failure(exc)
        if failure is None:
            raise
        raise WorkspaceError(failure[0]) from exc
    # A login profile may print before the listing; only what follows the
    # begin marker counts.
    out = _strip_begin(_as_text(result.stdout)).strip()
    if result.exit_status not in (0, None) or not out:
        raise WorkspaceError("browse failed")
    lines = out.splitlines()
    cwd = lines[0].strip() if lines else needle
    return _browse_from_ls(cwd, "", "\n".join(lines[1:]))


async def make_folder(user_id: int, host_id: int, parent: str, name: str) -> None:
    """Create one folder `name` inside `parent` (the folder picker's New folder)."""
    parent = parent if isinstance(parent, str) else ""
    name = name.strip() if isinstance(name, str) else ""
    if len(parent) > 400 or any(ord(ch) < 32 for ch in parent):
        raise WorkspaceError("invalid path")
    if not name or len(name) > 255 or name in (".", "..") or any(ch in name for ch in '/\\') or any(ord(ch) < 32 for ch in name):
        raise WorkspaceError("invalid folder name")
    cwd = parent.strip() or "~"
    row = await _host_fields(user_id, host_id)
    if row and row["auth_type"] == "agent":
        cmd = (f"New-Item -ItemType Directory -Path {_ps_literal(name)} -ErrorAction Stop | Out-Null"
               if _is_windows_row(row) else f"mkdir -- {shlex.quote(name)}")
        data = await _agent_call(user_id, host_id, "exec", {"cwd": cwd, "cmd": cmd, "timeout_ms": 10000}, 14)
        # agent_hub reports an exit it could not read as None: unknown is not 0.
        if not data.get("ok") or data.get("exit") != 0:
            raise WorkspaceError(_mkdir_error(_exec_text(data) or data.get("error")))
        return
    from . import ssh_pool

    try:
        conn = await ssh_pool.connection(user_id, host_id)
        cmd = _shell_prefix(cwd) + " && mkdir -- " + shlex.quote(name)
        result = await _ssh_capped_run(conn, f"bash -lc {shlex.quote(cmd)}", 15)
    except VaultLocked as exc:
        raise WorkspaceError("vault locked") from exc
    except Exception as exc:
        failure = _host_failure(exc)
        if failure is None:
            raise
        raise WorkspaceError(failure[0]) from exc
    if result.exit_status not in (0, None):
        raise WorkspaceError(_mkdir_error(result.stderr))


def _mkdir_error(text) -> str:
    detail = " ".join(str(text or "").split())
    if "exists" in detail.lower():
        return "a folder or file with that name already exists"
    return ("could not create the folder: " + detail[:200]) if detail else "could not create the folder"


# One SFTP subsystem per pooled SSH connection instead of one per tool call:
# SFTP requests multiplex over a single channel, and opening a channel costs
# round trips on every read/list/write.
_sftp_clients: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_sftp_open_locks: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
_host_homes: dict[int, str] = {}


class _SftpLease:
    """Borrowed pooled SFTP client. `async with` never closes it; a transport
    failure evicts it so the next call opens a fresh subsystem."""

    def __init__(self, conn, client):
        self._conn = conn
        self._client = client

    async def __aenter__(self):
        from . import ssh_pool

        ssh_pool.note_sftp_lease(self._conn, 1)
        return self._client

    async def __aexit__(self, exc_type, exc, tb):
        from . import ssh_pool

        # A cancelled read must not close another borrower's in-progress write.
        borrowers = ssh_pool.note_sftp_lease(self._conn, -1)
        if _sftp_transport_error(exc) or (not borrowers and isinstance(exc, (TimeoutError, asyncio.CancelledError))):
            if _sftp_clients.get(self._conn) is self._client:
                _sftp_clients.pop(self._conn, None)
                ssh_pool.note_cached_channel(self._conn, -1)
            with contextlib.suppress(Exception):
                self._client.exit()
        return False

    def __getattr__(self, name):
        return getattr(self._client, name)


def _sftp_transport_error(exc) -> bool:
    try:
        import asyncssh
    except ImportError:  # pragma: no cover
        return False
    lost = tuple(
        cls for cls in (
            getattr(asyncssh, "SFTPConnectionLost", None),
            getattr(asyncssh, "ConnectionLost", None),
            getattr(asyncssh, "ChannelOpenError", None),
        ) if cls is not None
    )
    return isinstance(exc, (*lost, BrokenPipeError, ConnectionError, EOFError))


async def _sftp(user_id, host_id):
    from . import ssh_pool

    conn = await ssh_pool.connection(user_id, host_id)
    client = _sftp_clients.get(conn)
    if client is not None:
        return _SftpLease(conn, client)
    lock = _sftp_open_locks.get(conn)
    if lock is None:
        lock = asyncio.Lock()
        _sftp_open_locks[conn] = lock
    async with lock:
        client = _sftp_clients.get(conn)
        if client is None:
            client = await conn.start_sftp_client()
            _sftp_clients[conn] = client
            ssh_pool.note_cached_channel(conn)
    return _SftpLease(conn, client)


def _sftp_missing(exc) -> bool:
    import asyncssh

    kinds = tuple(
        cls for cls in (getattr(asyncssh, "SFTPNoSuchFile", None), getattr(asyncssh, "SFTPNoSuchPath", None))
        if cls is not None
    )
    return isinstance(exc, (*kinds, FileNotFoundError))


def _sftp_denied(exc) -> bool:
    import asyncssh

    cls = getattr(asyncssh, "SFTPPermissionDenied", None)
    return isinstance(exc, PermissionError) or (cls is not None and isinstance(exc, cls))


def _sftp_error(exc, path: str, op: str) -> WorkspaceError:
    """A precise, actionable message for an SFTP failure (never 'Tool failed.')."""
    if _sftp_missing(exc):
        if op == "write":
            return WorkspaceError(f"parent directory of {path} does not exist")
        if op == "edit":
            return WorkspaceError(f"{path}: no such file or directory. Check the path with glob, or use write_file to create it.")
        return WorkspaceError(f"{path}: no such file or directory. Check the path with glob or list_dir")
    if _sftp_denied(exc):
        return WorkspaceError(f"permission denied: {path} ({op})")
    reason = str(getattr(exc, "reason", "") or exc or exc.__class__.__name__).strip()
    return WorkspaceError(f"{op} failed for {path}: {reason[:300]}")


async def _sftp_expand_home(sftp, path: str, key: int | None = None) -> str:
    for prefix in ("~", "$HOME"):
        if path == prefix or path.startswith(prefix + "/"):
            home = str(await sftp.realpath(".")).rstrip("/")
            if key is not None and home:
                _host_homes[key] = home
            return home + path[len(prefix):]
    return path


def _sftp_version(attrs) -> tuple:
    return tuple(getattr(attrs, field, None) for field in
                 ("size", "mtime", "mtime_ns", "permissions", "uid", "gid"))


def _content_version(attrs) -> tuple | None:
    """size + mtime: whether a file changed while it was being read."""
    if attrs is None:
        return None
    ver = tuple(getattr(attrs, field, None) for field in ("size", "mtime", "mtime_ns"))
    return None if all(v is None for v in ver) else ver


def _changed_during_edit(path: str) -> WorkspaceError:
    """Something else wrote the file between this edit's own stat and its
    publish. Nothing was written; a retry starts from the current content."""
    return WorkspaceError(f"{path} changed on disk while this edit was being written, so nothing was "
                          "written. Retry the edit against its current content.")


@contextlib.asynccontextmanager
async def _sftp_handle(sftp, path, mode, **kwargs):
    """A stalled close must not outlive a read/write whose deadline already fired."""
    handle = await sftp.open(path, mode, **kwargs)
    try:
        yield handle
    finally:
        async with asyncio.timeout(_SFTP_CLOSE_S):
            await handle.close()


_ABSENT = object()


async def _sftp_atomic_write(sftp, path: str, content: bytes, *, expected=None, prior=None):
    """Publish a complete sibling temp file, never unlink the destination first.

    Existing files keep their mode (re-applied after create so the umask
    cannot strip bits) and, where the server allows it, their owner. New
    files are created 0666 filtered by the host umask, like any editor.
    When the directory is not writable but the file is, fall back to a
    verified in-place rewrite instead of failing.
    """
    import asyncssh

    try:
        attrs = await sftp.lstat(path)
    except Exception as exc:
        if not _sftp_missing(exc):
            raise _sftp_error(exc, path, "write") from exc
        attrs = None
    if expected is _ABSENT and attrs is not None:
        raise _changed_during_edit(path)
    if attrs is not None and not stat.S_ISREG(attrs.permissions or 0):
        raise WorkspaceError("write target must be a regular file (not a symlink or directory)")
    mode = (attrs.permissions & 0o777) if attrs is not None else 0o666
    tmp = path + f".fuse-tmp.{uuid4().hex}"
    created = False
    try:
        try:
            async with _sftp_handle(sftp, tmp, "xb", attrs=asyncssh.SFTPAttrs(permissions=mode)) as handle:
                created = True
                await handle.write(content)
        except Exception as exc:
            if not created and attrs is not None and _sftp_denied(exc):
                await _sftp_write_in_place(sftp, path, content, expected=expected, prior=prior)
                return
            if isinstance(exc, WorkspaceError):
                raise
            raise _sftp_error(exc, path, "write") from exc
        if attrs is not None:
            chmod = getattr(sftp, "chmod", None)
            if chmod is not None:
                with contextlib.suppress(Exception):
                    await chmod(tmp, mode)
            chown = getattr(sftp, "chown", None)
            uid, gid = getattr(attrs, "uid", None), getattr(attrs, "gid", None)
            if chown is not None and uid is not None and gid is not None:
                with contextlib.suppress(Exception):
                    await chown(tmp, uid, gid)
        if expected is not None:
            try:
                current = _sftp_version(await sftp.lstat(path))
            except (asyncssh.SFTPError, FileNotFoundError) as exc:
                if _sftp_transport_error(exc):
                    raise
                if not _sftp_missing(exc):
                    raise _sftp_error(exc, path, "write") from exc
                current = _ABSENT
            if current != expected:
                raise _changed_during_edit(path)
            # SFTP v3 mtime has only whole seconds. Same-length changes can
            # have identical attributes, so compare the actual edit base too.
            if prior is not None:
                async with _sftp_handle(sftp, path, "rb") as handle:
                    offset = 0
                    while block := await handle.read(512 * 1024):
                        if not prior.startswith(block, offset):
                            raise _changed_during_edit(path)
                        offset += len(block)
                if offset != len(prior) or _sftp_version(await sftp.lstat(path)) != expected:
                    raise _changed_during_edit(path)
        try:
            if expected is _ABSENT:
                # Standard SFTP rename refuses a file created after the last stat.
                await sftp.rename(tmp, path)
            else:
                try:
                    await sftp.posix_rename(tmp, path)
                except asyncssh.SFTPOpUnsupported:
                    if attrs is not None:
                        raise WorkspaceError("server does not support atomic replacement; original file preserved")
                    await sftp.rename(tmp, path)
            created = False
        except (asyncssh.SFTPFileAlreadyExists, FileExistsError) as exc:
            raise _changed_during_edit(path) from exc
        except asyncssh.SFTPError as exc:
            if _sftp_transport_error(exc):
                raise
            raise _sftp_error(exc, path, "write") from exc
    finally:
        if created:
            with contextlib.suppress(Exception):
                async with asyncio.timeout(_SFTP_CLOSE_S):
                    await sftp.remove(tmp)


async def _ssh_link_count(user_id, host_id, path: str) -> int:
    """SFTP v3 omits the link count. A guess could split a hard link."""
    from . import ssh_pool

    quoted = _quote_host_path(path)
    cmd = f"stat -L -c %h -- {quoted} 2>/dev/null || stat -L -f %l -- {quoted} 2>/dev/null"
    with contextlib.suppress(Exception):
        async with asyncio.timeout(8):
            conn = await ssh_pool.connection(user_id, host_id)
            result = await _ssh_capped_run(conn, "sh -c " + shlex.quote(cmd), 8)
        text = result.stdout.strip()
        if result.exit_status == 0 and not result.stdout_clipped and text.isdecimal():
            count = int(text)
            if count > 0:
                return count
    raise WorkspaceError(f"could not verify the hard link count of {path}; nothing was written")


async def _sftp_publish(user_id, host_id, sftp, path: str, content: bytes, *, attrs=None, expected=None, prior=None) -> None:
    """Write through SFTP. An existing hard-linked file is rewritten in place
    (a rename would split it into two copies); everything else is published
    atomically via a sibling temp file."""
    if attrs is not None and await _ssh_link_count(user_id, host_id, path) > 1:
        await _sftp_write_in_place(sftp, path, content, expected=expected, prior=prior)
        return
    await _sftp_atomic_write(sftp, path, content, expected=expected, prior=prior)


async def _sftp_write_in_place(sftp, path: str, content: bytes, *, expected=None, prior=None) -> None:
    """Directory not writable, file writable: truncate-and-write the file itself.
    Only for an existing regular file, never through a symlink; the version is
    re-checked first."""
    try:
        attrs = await sftp.lstat(path)
    except Exception as exc:
        raise _sftp_error(exc, path, "write") from exc
    if not stat.S_ISREG(getattr(attrs, "permissions", 0) or 0):
        raise WorkspaceError("write target must be a regular file (not a symlink or directory)")
    if expected is not None and _sftp_version(attrs) != expected:
        raise _changed_during_edit(path)
    # Truncation happens at open. Never start without a complete recovery copy.
    try:
        async with _sftp_handle(sftp, path, "rb") as handle:
            original = await handle.read(_REPLACE_FILE_MAX + 1)
        current = await sftp.lstat(path)
    except Exception as exc:
        raise _sftp_error(exc, path, "read for recovery") from exc
    if len(original) > _REPLACE_FILE_MAX:
        raise WorkspaceError(
            f"{path} must be rewritten in place (it is hard-linked or its directory is not writable), "
            f"which keeps a copy for recovery and is limited to {_REPLACE_FILE_MAX} bytes. "
            "Nothing was written; apply the change with run_terminal_command instead"
        )
    if (len(original) != attrs.size or _sftp_version(current) != _sftp_version(attrs)
            or (prior is not None and original != prior)):
        raise _changed_during_edit(path)

    async def rewrite():
        truncated = False

        async def put(data):
            nonlocal truncated
            async with asyncio.timeout(_SFTP_REWRITE_S), _sftp_handle(sftp, path, "wb") as handle:
                truncated = True
                await handle.write(data)

        try:
            await put(content)
            if cancelled:
                raise asyncio.CancelledError
        except (Exception, asyncio.CancelledError) as exc:
            error = _sftp_error(exc, path, "write")
            if truncated:
                try:
                    await put(original)
                except Exception as restore_error:
                    raise WorkspaceError(
                        f"{error.detail}; recovery failed. {path} may now be truncated, so the outcome is unknown. "
                        "Read it before retrying."
                    ) from restore_error
            elif isinstance(exc, TimeoutError) or _sftp_transport_error(exc):
                raise WorkspaceError(f"{path}: no reply to the truncating open; the outcome is unknown. "
                                     "Read it before retrying.") from exc
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise error from exc

    # Drain even repeated stops before the mutation lock and SFTP lease go away.
    cancelled = False
    task = asyncio.create_task(rewrite())
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
        except Exception:
            break
    # A failed restore must reach the caller even if Stop caused the restore.
    task.result()
    if cancelled:
        raise asyncio.CancelledError


async def _sftp_read_window(handle, offset: int, limit: int) -> tuple[bytes, bool]:
    """Skip preceding lines in bounded blocks; retain at most one output window.

    The scan ceiling is explicit, rather than misreporting a byte cap as EOF.
    """
    skipped = 0
    scanned = 0
    result = bytearray()
    async with asyncio.timeout(30):
        while scanned < 64 * 1024 * 1024:
            block = await handle.read(_SSH_OUT_MAX)
            if not block:
                return bytes(result), False
            scanned += len(block)
            if skipped < offset - 1:
                needed = offset - 1 - skipped
                count = block.count(b"\n")
                if count < needed:
                    skipped += count
                    continue
                at = 0
                for _ in range(needed):
                    at = block.index(b"\n", at) + 1
                skipped = offset - 1
                block = block[at:]
            room = _SSH_OUT_MAX - len(result)
            result.extend(block[:room])
            if result.count(b"\n") > limit:
                return bytes(result), True
            if len(result) >= _SSH_OUT_MAX:
                # A window that fills exactly at EOF is the whole rest of the file.
                return bytes(result), len(block) > room or bool(await handle.read(1))
    raise WorkspaceError("read scan exceeds 64 MiB; narrow the file or use grep")


def _not_utf8(data: bytes) -> bool:
    """Not UTF-8 text; a character cut at the end of a read window is not
    evidence of that."""
    try:
        codecs.getincrementaldecoder("utf-8")().decode(data)
    except UnicodeDecodeError:
        return True
    return False


def _decode_text(data: bytes) -> str:
    if b"\x00" in data:
        raise WorkspaceError("file is not UTF-8 text (contains NUL bytes); it looks binary. Inspect it with run_terminal_command (file, xxd, strings)")
    try:
        return data.decode()
    except UnicodeDecodeError:
        return data.decode("utf-8", "replace")


def _connector_read_too_big(data: dict) -> bool:
    text = _exec_text(data).lower()
    return "exceeds 65536" in text or "output exceeds" in text or "byte limit" in text


def _agent_read_clipped(data: dict, source: str) -> bool:
    return (
        bool(data.get("truncated"))
        or source.endswith("\n[fuse-agent: output truncated]\n")
        or len(source.encode()) >= _SSH_OUT_MAX - 4
    )


async def _connector_page(user_id, host_id, path, offset, limit, continuation):
    args = {"path": path, "offset": offset, "limit": limit, "page": True}
    if continuation:
        args["cursor"], args["identity"] = continuation
    data = await _agent_call(user_id, host_id, "read", args, 30)
    if not data.get("ok"):
        if not continuation and "is a directory" in _exec_text(data).lower():
            raise WorkspaceError("path is a directory; use list_dir to list it")
        raise _agent_error(data, "read failed")
    try:
        page = json.loads(data["out"])
        text, cursor, identity, eof = page["text"], page["cursor"], page["identity"], page["eof"]
        if (not isinstance(text, str) or type(cursor) is not int or not 0 <= cursor <= 64 * 1024 * 1024
                or not isinstance(identity, str) or not 0 < len(identity) <= 512 or type(eof) is not bool
                or (not eof and not text.endswith("\n")) or "\x00" in text
                or text.count("\n") + int(bool(text) and not text.endswith("\n")) > limit):
            raise ValueError
        if continuation and identity != continuation[1]:
            raise WorkspaceError("file changed while it was being read; retry read_file")
        start = cursor - len(text.encode("utf-8"))
        if start < 0 or (continuation and start != continuation[0]) or (offset == 1 and start != 0):
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise WorkspaceError("invalid connector read response") from None
    return text, None if eof else (cursor, identity)


async def _agent_read_ahead(user_id, host_id, path: str, offset: int, limit: int) -> tuple[str, bool] | None:
    """One read of limit+1 lines: (the first `limit` lines, whether more
    follow). None when the connector caps the page below limit+1 or the read
    did not come back whole; _agent_read_page then reads as before."""
    if limit >= _READ_MAX_LINES:  # the connector's own cap per read
        return None
    data = await _agent_call(user_id, host_id, "read", {"path": path, "offset": offset, "limit": limit + 1}, 30)
    source = str(data.get("out") or "")
    if not data.get("ok") or _agent_read_clipped(data, source):
        return None
    lines = source.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if len(lines) <= limit:
        return source, False
    return "\n".join(lines[:limit]) + "\n", True


async def _agent_read_page(user_id, host_id, path: str, offset: int, limit: int) -> tuple[str, int]:
    """Connector read that shrinks the page instead of failing when the slice
    exceeds the connector's 64KB frame. Returns (source, lines_requested)."""
    attempt = limit
    while True:
        data = await _agent_call(user_id, host_id, "read", {"path": path, "offset": offset, "limit": attempt}, 30)
        if data.get("ok"):
            source = str(data.get("out") or "")
            if not _agent_read_clipped(data, source):
                return source, attempt
        elif not _connector_read_too_big(data):
            probe = await _agent_call(user_id, host_id, "list", {"path": path}, 15)
            if probe.get("ok"):
                raise WorkspaceError("path is a directory; use list_dir to list it")
            raise _agent_error(data, "read failed")
        if attempt <= 1:
            raise WorkspaceError(
                f"line {offset} is longer than the connector's 64KB read frame; inspect it with grep"
            )
        attempt = max(1, attempt // 2)


def _image_read_error(data):
    detail = " ".join(str(data.get(key) or "") for key in ("err", "error")).strip()
    if any(word in detail.lower() for word in ("unknown op", "unsupported op", "not supported")):
        return WorkspaceError("image read requires read_binary support; update the connector")
    return WorkspaceError("connector image read failed: " + (detail[:1000] or "no error detail returned"))


def _image_arguments(args, magic):
    if magic and ("offset" in args or "limit" in args):
        raise WorkspaceError("offset and limit apply only to text files; omit them when reading an image")
    if not magic and "frame" in args:
        raise WorkspaceError("frame applies only to supported image files, not text")


# read_binary chunk: 1.8.0 connectors read only the requested range, so a
# larger chunk (base64 + envelope under agent_hub.RESULT_CHARS) cuts round
# trips 5x. Older ones re-hash the whole file per call and accept 32 KiB.
_BINARY_CHUNK = 184320
_BINARY_CHUNK_VERSION = (1, 8, 0)


def _binary_chunk(version: str) -> int:
    return _BINARY_CHUNK if _parse_version(version) >= _BINARY_CHUNK_VERSION else 32768


def _utf16_text(blob: bytes) -> str | None:
    """UTF-16 text with a BOM (Windows PowerShell's > and Out-File default),
    which line reads reject for its NUL bytes. None for anything else."""
    if not blob.startswith((b"\xff\xfe", b"\xfe\xff")):
        return None
    try:
        return blob.decode("utf-16")
    except UnicodeDecodeError:
        return None


def _bytes_text(blob: bytes) -> str | None:
    """A whole file's bytes as text: UTF-16 with a BOM, else UTF-8 with bad
    bytes replaced (as SSH reads show them). None for binary (NUL bytes)."""
    text = _utf16_text(blob)
    if text is not None or b"\x00" in blob:
        return text
    return blob.decode("utf-8", "replace")


def _text_read(alias, path, text: str, args):
    offset = _int_arg(args, "offset", 1, 1, 10_000_000)
    limit = _int_arg(args, "limit", _READ_DEFAULT_LIMIT, 1, _READ_MAX_LINES)
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    lines = [line.removesuffix("\r") for line in lines]
    if offset > 1 and offset > len(lines):
        raise WorkspaceError(f"offset {offset} is beyond the end of the file")
    chunk = lines[offset - 1:offset - 1 + limit]
    body = _read_render(chunk, offset, total=len(lines), more=offset - 1 + len(chunk) < len(lines),
                        max_chars=_READ_MAX_CHARS)
    return _label(alias, body), {"name": "read_file", "status": "done", "host": alias,
                                 "path": path, "preview": "\n".join(chunk[:24])[:800]}


async def _image_read(user_id, host_id, alias, path, args, *, probe=False, text_only=False):
    """A picture, or a file a line read refused shown as text; text_only: just that text."""
    try:
        async with asyncio.timeout(120):
            return await _image_read_bounded(user_id, host_id, alias, path, args, probe=probe, text_only=text_only)
    except asyncio.TimeoutError:
        raise WorkspaceError("file read exceeded the time limit") from None


async def _image_read_bounded(user_id, host_id, alias, path, args, *, probe=False, text_only=False):
    from . import file_images

    payload = bytearray()
    if await _is_agent(user_id, host_id):
        from . import agent_hub

        from .workspace_ops.copy import binary_tail, decode_binary
        chunk_max = _binary_chunk(agent_hub.connector_version(user_id, host_id))

        async def read(offset, limit):
            data = await _agent_call(user_id, host_id, "read_binary", {
                "path": path, "offset": offset, "limit": limit,
            }, 30)
            if not data.get("ok"):
                raise _image_read_error(data)
            try:
                if "out" in data:
                    data = json.loads(data["out"])
                if not isinstance(data, dict):
                    raise ValueError
                if not data.get("ok"):
                    raise _image_read_error(data)
                return decode_binary(data, limit)
            except (TypeError, ValueError):
                raise WorkspaceError("invalid connector binary response") from None

        first, size, identity, eof = await read(0, chunk_max)
        _image_arguments(args, file_images.image_magic(first))
        if probe and not file_images.image_magic(first):
            return None
        if size > file_images.MAX_SOURCE:
            raise WorkspaceError("file exceeds 20 MiB; read part of it with grep or run_terminal_command")
        if len(first) != min(size, chunk_max) or eof != (len(first) == size):
            raise WorkspaceError("incomplete connector image read")
        payload.extend(first)
        changed = "image changed while it was being read; retry read_file"
        async with contextlib.aclosing(binary_tail(read, chunk_max, first, size, identity, changed)) as tail:
            async for chunk in tail:
                payload.extend(chunk)
    else:
        lease = await _sftp(user_id, host_id)
        async with lease as sftp:
            try:
                path = await _sftp_expand_home(sftp, path, int(host_id))
                async with _sftp_handle(sftp, path, "rb") as handle:
                    before = await handle.stat()
                    if not stat.S_ISREG(getattr(before, "permissions", 0) or 0):
                        raise WorkspaceError("image source must be a regular file")
                    chunk = await handle.read(32768)
                    _image_arguments(args, file_images.image_magic(chunk))
                    if probe and not file_images.image_magic(chunk):
                        return None
                    if (getattr(before, "size", 0) or 0) > file_images.MAX_SOURCE:
                        raise WorkspaceError("file exceeds 20 MiB; read part of it with grep or run_terminal_command")
                    while chunk:
                        payload.extend(chunk)
                        if len(payload) > file_images.MAX_SOURCE:
                            raise WorkspaceError("file exceeds 20 MiB; read part of it with grep or run_terminal_command")
                        chunk = await handle.read(min(32768, file_images.MAX_SOURCE + 1 - len(payload)))
                    after = await handle.stat()
                    if _content_version(before) != _content_version(after) or len(payload) != before.size:
                        raise WorkspaceError("image changed while it was being read; retry read_file")
            except WorkspaceError:
                raise
            except Exception as exc:
                if _sftp_transport_error(exc):
                    raise
                raise _sftp_error(exc, path, "read") from exc
    blob = bytes(payload)
    magic = file_images.image_magic(blob)
    if text_only or not magic:
        if probe:
            return None
        text = None if magic else _bytes_text(blob)
        if text is not None and text_only:
            return text
        if text is not None:
            labeled, rec = _text_read(alias, path, text, args)
            return labeled, {**rec, "read_fallback": True}
        # Routed here by a NUL-byte read, not by an image extension: the file
        # is binary, not a broken image.
        raise WorkspaceError(
            "file is binary (not UTF-8 text; contains NUL bytes) and not a supported image; "
            "use grep to search it or run_terminal_command (e.g. xxd, file) to inspect it"
        )
    try:
        image = await file_images.decode_image(blob, args.get("frame", 0))
    except asyncio.TimeoutError:
        raise WorkspaceError("image decoding exceeded the time limit") from None
    except ValueError as exc:
        raise WorkspaceError(str(exc)) from None
    body = (f"Image: {image['format']}, {image['original_width']}×{image['original_height']}; "
            f"displayed {image['width']}×{image['height']}. "
            f"Frame {image['frame']} (zero-based) of {image['frames']}; only this frame is shown.")
    if image["mime"] == "image/jpeg" and image["format"] != "JPEG":
        body += " Re-encoded as JPEG to keep requests small; fine detail may show compression artifacts."
    return _label(alias, body), {"name": "read_file", "status": "done", "host": alias,
                                 "path": path, "preview": body, "image": image}


def _image_args(args: dict) -> bool:
    """A read of a picture (by its extension, or a frame of one): it is shown to
    the model, so run_code's raw reads hand it to the image path too."""
    from . import file_images

    return posixpath.splitext(str(args.get("path") or ""))[1].lower() in file_images.EXTENSIONS or "frame" in args


async def _read(user_id, host_id, alias, args, root, *, windows: bool = False, max_chars: int | None = None,
                raw: bool = False, continuation=None):
    path = _confine(str(args.get("path") or ""), root, windows=windows)
    from . import file_images

    if not raw and (posixpath.splitext(path)[1].lower() in file_images.EXTENSIONS or "frame" in args):
        result = await _image_read(user_id, host_id, alias, path, args, probe=True)
        if result is not None:
            return result
    offset = _int_arg(args, "offset", 1, 1, 10_000_000)
    limit = _int_arg(args, "limit", _READ_DEFAULT_LIMIT, 1, _READ_MAX_LINES)
    chars = _READ_MAX_CHARS if max_chars is None else max_chars
    if await _is_agent(user_id, host_id):
        limit = min(limit, _READ_MAX_LINES)
        try:
            if _file_protocol(user_id, host_id):
                source, continuation = await _connector_page(user_id, host_id, path, offset, limit, continuation)
                ahead = (source, continuation is not None)
            elif continuation:
                raise WorkspaceError("connector changed while reading; retry read_file")
            else:
                ahead = None if raw else await _agent_read_ahead(user_id, host_id, path, offset, limit)
            if ahead is not None:
                source, got_limit = ahead[0], limit
            else:
                source, got_limit = await _agent_read_page(user_id, host_id, path, offset, limit)
        except WorkspaceError as exc:
            if not raw and any(word in exc.detail.lower() for word in ("binary", "nul", "utf-8", "utf8", "read frame")):
                return await _image_read(user_id, host_id, alias, path, args)
            raise
        # Text that merely starts like an image ("BMW ...", "GIF89a is ...")
        # stays text: an image needs binary evidence too.
        if not raw and ("\x00" in source or (
                "\ufffd" in source and file_images.image_magic(source.encode("latin-1", "replace")))):
            return await _image_read(user_id, host_id, alias, path, args)
        if not raw and source.startswith(("\ufffd\ufffd\ufffd", r"\xff\xd8\xff", r"\u00ff\u00d8\u00ff")):
            result = await _image_read(user_id, host_id, alias, path, args, probe=True)
            if result is not None:
                return result
        chunk = source.split("\n")
        if chunk and chunk[-1] == "":
            chunk.pop()
        chunk = [line.removesuffix("\r") for line in chunk]
        if not chunk and offset > 1:
            raise WorkspaceError(f"offset {offset} is beyond the end of the file")
        if raw:
            body = source[:chars]
            more = ahead[1] if ahead is not None else len(chunk) >= got_limit
            return _label(alias, body), {
                "name": "read_file",
                "status": "done",
                "host": alias,
                "path": path,
                "preview": body[:800],
                "next_offset": offset + len(chunk) if more else None,
                "continuation": continuation, "page_limit": got_limit,
            }
        more = False
        total = None
        if ahead is not None:
            more = ahead[1]
            if not more:
                total = offset - 1 + len(chunk)
        elif len(chunk) >= got_limit:
            # A full page: look one line past it rather than guessing, so a
            # file with exactly `limit` lines is not reported as continuing.
            nxt = await _agent_call(user_id, host_id, "read", {"path": path, "offset": offset + len(chunk), "limit": 1}, 15)
            more = not (nxt.get("ok") and not str(nxt.get("out") or ""))
            if not more:
                total = offset - 1 + len(chunk)
        else:
            total = offset - 1 + len(chunk)
        body = _read_render(chunk, offset, total=total, more=more, max_chars=chars)
        return _label(alias, body), {
            "name": "read_file",
            "status": "done",
            "host": alias,
            "path": path,
            "preview": "\n".join(chunk[:24])[:800],
        }
    lease = await _sftp(user_id, host_id)
    async with lease as sftp:
        try:
            async with asyncio.timeout(15):
                path = await _sftp_expand_home(sftp, path, int(host_id))
                # stat, not lstat: the gate judged a symlink by its real target.
                attrs = await sftp.stat(path)
                mode = attrs.permissions or 0
                if stat.S_ISDIR(mode):
                    raise WorkspaceError("path is a directory; use list_dir to list it")
                if not stat.S_ISREG(mode):
                    raise WorkspaceError("read target must be a regular file")
                async with _sftp_handle(sftp, path, "rb") as handle:
                    data, bytes_truncated = await _sftp_read_window(handle, offset, limit)
        except (WorkspaceError, TimeoutError):
            raise
        except Exception as exc:
            if _sftp_transport_error(exc):
                raise
            raise _sftp_error(exc, path, "read") from exc
    if not raw and isinstance(data, bytes) and (b"\x00" in data or (file_images.image_magic(data) and _not_utf8(data))):
        return await _image_read(user_id, host_id, alias, path, args)
    text = _decode_text(data) if isinstance(data, bytes) else str(data)
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines and offset > 1:
        raise WorkspaceError(f"offset {offset} is beyond the end of the file")
    if bytes_truncated and len(lines) <= limit:
        if len(lines) == 1:
            if raw:
                raise WorkspaceError("line exceeds the read byte limit; use grep")
            return await _image_read(user_id, host_id, alias, path, args)
        lines.pop()  # never present a byte-clipped final line as complete
    chunk = lines[:limit]
    total = offset - 1 + len(lines) if not bytes_truncated else None
    more = len(chunk) < len(lines) or bytes_truncated
    if raw:
        body = ("\n".join(chunk) + ("\n" if chunk and (more or text.endswith("\n")) else ""))[:chars]
        return _label(alias, body), {
            "name": "read_file",
            "status": "done",
            "host": alias,
            "path": path,
            "preview": body[:800],
            "next_offset": offset + len(chunk) if more else None,
        }
    chunk = [line.removesuffix("\r") for line in chunk]
    body = _read_render(chunk, offset, total=total, more=more, max_chars=chars)
    return _label(alias, body), {
        "name": "read_file",
        "status": "done",
        "host": alias,
        "path": path,
        "preview": "\n".join(chunk[:24])[:800],
    }


_LIST_MAX_DEPTH = 5


_LIST_SCAN_PARALLEL = 8


async def _sftp_scan(sftp, full: str) -> list:
    """One directory's entries without . and .., stopping past _LIST_SCAN_MAX
    (the listing stops there anyway)."""
    entries = []
    async for entry in sftp.scandir(full):
        if str(entry.filename or "") not in ("", ".", ".."):
            entries.append(entry)
            if len(entries) > _LIST_SCAN_MAX:
                break
    return entries


async def _list_tree(user_id, host_id, path: str, depth: int, *, windows: bool) -> tuple[list[str], bool]:
    """Recursive listing to `depth` levels. Returns (relative names, more)."""
    names: list[str] = []
    more = False
    if await _is_agent(user_id, host_id):
        if windows:
            # Native walk (connector 1.4.0+): PowerShell recursion is not a
            # dependable listing primitive across Windows hosts.
            if not await _connector_supports(user_id, host_id, "list_depth"):
                raise await _outdated_connector(user_id, host_id, "list_dir depth")
            data = await _agent_call(user_id, host_id, "list", {"path": path, "depth": depth}, 18)
            if not data.get("ok"):
                raise _agent_error(data, "list failed")
        else:
            data = await _agent_call(
                user_id, host_id, "exec",
                {"cwd": _agent_cwd(path), "cmd": _tree_cmd_posix(depth, path), "timeout_ms": 15000}, 18,
            )
            if not data.get("ok") and not _pipe_ok_exit(data.get("exit"), _exec_text(data), no_match_ok=False):
                raise _agent_error(data, "list failed")
        out = str(data.get("out") or "")
        if data.get("truncated") or out.endswith("\n[fuse-agent: output truncated]\n"):
            out = out.replace("\n[fuse-agent: output truncated]\n", "")
            out = out.rsplit("\n", 1)[0] if "\n" in out else ""
            more = True
        for line in out.split("\n"):
            line = line.removesuffix("\r").removeprefix("./")
            if line and line not in ("./", "."):
                names.append(line)
        if len(names) > _LIST_SCAN_MAX:
            names, more = names[:_LIST_SCAN_MAX], True
        return names, more
    lease = await _sftp(user_id, host_id)
    async with lease as sftp:
        try:
            base = await _sftp_expand_home(sftp, path, int(host_id))
            queue: list[tuple[str, str, int]] = [("", base, 1)]
            while queue and not more:
                # A few directories at a time, merged in queue order: the same
                # names, limit and first error as one scandir after another.
                batch, queue = queue[:_LIST_SCAN_PARALLEL], queue[_LIST_SCAN_PARALLEL:]
                scans = await asyncio.gather(*(_sftp_scan(sftp, full) for _, full, _ in batch), return_exceptions=True)
                for (rel, full, level), entries in zip(batch, scans):
                    if isinstance(entries, BaseException):
                        raise entries
                    for entry in entries:
                        name = str(entry.filename or "")
                        try:
                            perms = int(entry.attrs.permissions or 0)
                        except Exception:
                            perms = 0
                        child = f"{rel}{name}"
                        if stat.S_ISDIR(perms):
                            names.append(child + "/")
                            if level < depth and name not in _SEARCH_SKIP_DIRS:
                                queue.append((child + "/", posixpath.join(full, name), level + 1))
                        else:
                            names.append(child)
                        if len(names) > _LIST_SCAN_MAX:
                            more = True
                            break
                    if more:
                        break
        except WorkspaceError:
            raise
        except Exception as exc:
            if _sftp_transport_error(exc):
                raise
            raise _sftp_error(exc, path, "list") from exc
    return names, more


async def _list(user_id, host_id, alias, args, root, *, windows: bool = False, run_id: str = ""):
    path = _confine(str(args.get("path") or "."), root, windows=windows)
    depth = _int_arg(args, "depth", 1, 1, _LIST_MAX_DEPTH)
    if depth > 1:
        names, more = await _list_tree(user_id, host_id, path, depth, windows=windows)
        names.sort()
        shown = names[:_LIST_MAX_ENTRIES]
        listing = "\n".join(shown) if shown else "(no entries)"
        if more or len(names) > _LIST_MAX_ENTRIES:
            count = f"at least {len(names)}" if more else str(len(names))
            listing += (
                f"\n(showing {len(shown)} of {count} entries to depth {depth}; vendor/build directories are "
                "listed but not expanded. Lower depth, list a subdirectory, or use glob)"
            )
        return _label(alias, listing), {"name": "list_dir", "status": "done", "host": alias, "path": path, "preview": listing[:800]}
    names: list[str] = []
    more = False
    if await _is_agent(user_id, host_id):
        out = ""
        got = False
        truncated = False
        if not windows:
            # -p marks dirs; -U prints as readdir so head can stop early instead
            # of waiting for ls to sort a huge directory. Sorting happens here,
            # after collection, within the sample if the scan was capped.
            try:
                data = await _agent_call(
                    user_id,
                    host_id,
                    "exec",
                    {
                        "cwd": _agent_cwd(path),
                        "cmd": f"set -o pipefail; ls -1ApU -- | head -n {_LIST_SCAN_MAX + 1}",
                        "timeout_ms": 8000,
                    },
                    10,
                )
                if data.get("ok") or _pipe_ok_exit(
                    data.get("exit"), _exec_text(data), no_match_ok=False
                ):
                    out = data.get("out") or ""
                    got = True
                    truncated = bool(data.get("truncated")) or out.endswith("\n[fuse-agent: output truncated]\n")
            except WorkspaceError as exc:
                if "offline" in exc.detail:
                    raise
        if not got:
            data = await _agent_call(user_id, host_id, "list", {"path": path}, 10)
            if not data.get("ok"):
                raise _agent_error(data, "list failed")
            out = data.get("out") or ""
            truncated = bool(data.get("truncated"))
        if truncated:
            # Keep only complete lines of a clipped frame.
            out = out.replace("\n[fuse-agent: output truncated]\n", "")
            out = out.rsplit("\n", 1)[0] if "\n" in out else ""
            more = True
        names = [
            ln
            for ln in out.splitlines()
            if ln.strip() and ln.strip().rstrip("/") not in (".", "..")
        ]
        if len(names) > _LIST_SCAN_MAX:
            names = names[:_LIST_SCAN_MAX]
            more = True
    else:
        lease = await _sftp(user_id, host_id)
        async with lease as sftp:
            try:
                path = await _sftp_expand_home(sftp, path, int(host_id))
                async for entry in sftp.scandir(path):
                    name = str(entry.filename or "")
                    if not name or name in (".", ".."):
                        continue
                    try:
                        perms = int(entry.attrs.permissions or 0)
                    except Exception:
                        perms = 0
                    if stat.S_ISDIR(perms):
                        name += "/"
                    names.append(name)
                    if len(names) > _LIST_SCAN_MAX:
                        more = True
                        break
            except WorkspaceError:
                raise
            except Exception as exc:
                if _sftp_transport_error(exc):
                    raise
                raise _sftp_error(exc, path, "list") from exc
    names.sort()
    total = len(names)
    shown = names[:_LIST_MAX_ENTRIES]
    listing = "\n".join(shown) if shown else "(no entries)"
    if more or total > _LIST_MAX_ENTRIES:
        count = f"at least {total}" if more else str(total)
        order = "sorted sample from an incomplete scan" if more else "alphabetically"
        listing += (
            f"\n(showing {len(shown)} of {count} entries, {order}; "
            "use glob with a pattern to find specific files)"
        )
    return _label(alias, listing), {"name": "list_dir", "status": "done", "host": alias, "path": path,
                                    "preview": listing[:800], "truncated": more or total > len(shown)}


async def _tool_exec(user_id, host_id, cmd: str, cwd: str, seconds: int) -> dict:
    """Run a bounded, read-only tool command (grep/glob/list) on either
    transport. Returns {exit, out, err, timed_out}; never raises on a
    timeout — partial stdout is kept."""
    if await _is_agent(user_id, host_id):
        data = await _agent_call(
            user_id,
            host_id,
            "exec",
            {"cwd": _agent_cwd(cwd or "~"), "cmd": cmd, "timeout_ms": int((seconds + 3) * 1000)},
            seconds + 6,
            enrich=False,  # enriched errors can include stdout, which is search content
        )
        code = data.get("exit")
        try:
            code = int(code) if code not in (None, "") else None
        except (TypeError, ValueError, OverflowError):
            code = None
        if code is None and data.get("ok"):
            code = 0
        timed = _agent_timed_out(data) or code == 124
        return {"exit": code, "out": str(data.get("out") or ""), "err": str(data.get("err") or ""),
                "error": str(data.get("error") or ""), "timed_out": timed,
                "clipped": bool(data.get("truncated"))}
    from . import ssh_pool

    conn = await ssh_pool.connection(user_id, host_id)
    result = await _ssh_capped_run(conn, "bash -lc " + shlex.quote(_ssh_tool_script(cwd, cmd)), seconds + 5)
    # Exit 1 means no matches only after the wrapper reached the command.
    if result.exit_status == 1 and _SSH_BEGIN not in result.stdout:
        detail = result.stderr.strip()[:300] or "working directory unavailable"
        raise WorkspaceError(f"Could not start the command in {cwd or '~'}: {detail}")
    return {
        "exit": result.exit_status,
        "out": _strip_begin(result.stdout),
        "err": result.stderr,
        "error": "",
        "timed_out": result.timed_out or result.exit_status == 124,
        "clipped": result.stdout_clipped,
    }


async def _grep(user_id, host_id, alias, args, root, *, windows: bool = False, code: bool = False):
    """code: a grep run_code made, which may ask for more matches (its code filters them)."""
    pattern = str(args.get("pattern") or "")
    if not pattern:
        raise WorkspaceError("invalid pattern")
    if len(pattern) > _GREP_MAX_PATTERN:
        raise WorkspaceError(f"pattern exceeds {_GREP_MAX_PATTERN} characters; split the search")
    regex = pattern
    if _as_bool(args.get("literal")):
        if "\n" in pattern or "\x00" in pattern:
            raise WorkspaceError("literal search needs one line without NUL bytes")
        regex = "".join(_ere_char(c) for c in pattern)
    include = _grep_include_arg(args)
    # The native Windows walk stops at 200 hits even when run_code asks for more.
    native = windows and await _is_agent(user_id, host_id)
    ceiling = _CODE_GREP_MAX_MATCHES if code and not native else _GREP_MAX_MATCHES
    max_matches = _grep_max_matches(args, ceiling)
    ignore_case = _as_bool(args.get("case_insensitive"))
    no_ignore = _as_bool(args.get("no_ignore"))
    mode = _grep_mode_arg(args)
    context = _int_arg(args, "context", 0, 0, _GREP_MAX_CONTEXT) if mode == "content" else 0
    path = _confine(str(args.get("path") or "."), root, windows=windows)
    from .permissions import is_secret_path

    # An explicitly named secret file went through the permission gate's
    # secret prompt; directory searches never print secret-file contents.
    target_secret = is_secret_path(path)
    notes: list[str] = []
    if native:
        # Windows connector grep is native WalkDir; bash `command -v rg` is not.
        include = _scope_glob(include, path, _search_target(path, root, windows=True)[1], windows=True)
        req = {"path": path, "pattern": ("(?i)" + regex) if ignore_case else regex, "include": include, "max_matches": max_matches, "no_ignore": no_ignore}
        if mode != "content" or context:
            if not await _connector_supports(user_id, host_id, "grep_modes"):
                raise await _outdated_connector(user_id, host_id, "grep output_mode/context")
            req.update(mode={"files_with_matches": "files", "count": "count"}.get(mode, "content"), context=context)
        # timeout_s: connectors that know it stop the walk there and send what
        # they found, flagged timeout, instead of outliving Fuse's wait.
        req["timeout_s"] = _GREP_TIMEOUT
        data = await _agent_call(user_id, host_id, "grep", req, _GREP_TIMEOUT + 2)
        if not data.get("ok"):
            raise _agent_error(data, "grep failed")
        if data.get("timeout"):
            notes.extend(_search_status({"timed_out": True}, "grep"))
        out, clipped = _strip_connector_clip(str(data.get("out") or ""), bool(data.get("truncated")))
        out = _render_grep_output(out)
        # The native walk stops at 64 KiB; transport truncation only flags strictly larger replies.
        if clipped or len(out.encode()) >= _SSH_OUT_MAX:
            notes.append(_clip_note("grep"))
        strip_root = root
        # The connector stops at exactly max_matches: a full result may be cut.
        probed = False
    else:
        cwd, target = _search_target(path, root, windows=windows)
        include = _scope_glob(include, path, target)
        cmd = _grep_search_cmd(
            regex, target, include=include, max_matches=max_matches,
            ignore_case=ignore_case, no_ignore=no_ignore, timeout_s=_GREP_TIMEOUT,
            context=context, mode=mode, skip_base=_search_skip_name(path),
        )
        data = await _tool_exec(user_id, host_id, cmd, cwd, _GREP_TIMEOUT)
        notes.extend(_search_status(data, "grep"))
        out, clipped = _strip_connector_clip(str(data.get("out") or ""), bool(data.get("clipped")))
        out = _reroot_lines(out, target)
        if clipped:
            notes.append(_clip_note("grep"))
        strip_root = ""
        probed = True
    rows, hidden, more = _format_search_lines(
        out, root=strip_root, windows=windows, grep=True, hide_secrets=not target_secret,
        cap_lines=max_matches, mode=mode, probed=probed,
    )
    truncated = more or bool(notes)
    if mode != "content":
        rows = sorted(rows)[:max_matches]
    if hidden:
        notes.append(
            f"({hidden} result(s) in secret-named files such as .env were withheld; "
            "read_file that file to request the user's approval)"
        )
    if more and not any("timed out" in n for n in notes):
        unit = "files" if mode != "content" else "matches"
        hint = f"pass max_matches up to {ceiling} or " if max_matches < ceiling else ""
        partial = "results may be partial; " if native else ""
        notes.insert(0, f"(showing the first {max_matches} {unit}; {partial}{hint}narrow path/include)")
    if not rows and include and not no_ignore and not windows:
        notes.append(
            f"(include {include} is relative to path; .gitignored files are skipped — pass no_ignore:true "
            "to search them, or set path to one file to search just that file)"
        )
    body, packed_cut = _pack_search_rows(rows, notes, budget=_CODE_SEARCH_OUT_CHARS if code else _SEARCH_OUT_CHARS)
    preview = "\n".join(body.splitlines()[:20])[:800]
    empty = "(no matches)" if mode != "files_with_matches" else "(no matching files)"
    return _label(alias, body or empty), {
        "name": "grep",
        "status": "done",
        "host": alias,
        "path": path,
        "pattern": pattern[:200],
        "preview": preview,
        "truncated": truncated or packed_cut,
    }


# The Windows connector's native glob: Fuse's wait, and the walk's own
# deadline 2s inside it so partial results arrive before Fuse gives up.
_GLOB_AGENT_TIMEOUT = 14


async def _glob(user_id, host_id, alias, args, root, *, windows: bool = False, code: bool = False):
    """code: a glob run_code made, which gets more paths (its code filters them)."""
    pattern = _confine_glob(str(args.get("pattern") or ""), root, windows=windows)
    path = _confine(str(args.get("path") or "."), root, windows=windows)
    no_ignore = _as_bool(args.get("no_ignore"))
    order = _glob_order_arg(args)
    # The native Windows walk only returns the first 400 paths.
    native = windows and await _is_agent(user_id, host_id)
    limit = _CODE_GLOB_MAX_PATHS if code and not native else _GLOB_MAX_PATHS
    notes: list[str] = []
    if native:
        pattern = _scope_glob(pattern, path, _search_target(path, root, windows=True)[1], windows=True)
        req = {"path": path, "pattern": pattern, "no_ignore": no_ignore}
        native_order = "path"
        if order == "modified":
            if await _connector_supports(user_id, host_id, "glob_sort"):
                req["sort"] = native_order = "modified"
            else:
                notes.append("(sorted by path: this connector version cannot sort by modification time yet)")
        req["timeout_s"] = _GLOB_AGENT_TIMEOUT - 2
        data = await _agent_call(user_id, host_id, "glob", req, _GLOB_AGENT_TIMEOUT)
        if not data.get("ok"):
            raise _agent_error(data, "glob failed")
        if data.get("timeout"):
            notes.append(
                f"(glob timed out after {_GLOB_AGENT_TIMEOUT - 2}s; results are partial. Narrow path or pattern.)"
            )
        out, clipped = _strip_connector_clip(str(data.get("out") or ""), bool(data.get("truncated")))
        if clipped:
            notes.append(_clip_note("glob"))
        strip_root = root
        order = native_order
        probed = False
    else:
        cwd, target = _search_target(path, root, windows=windows)
        pattern = _scope_glob(pattern, path, target)
        cmd = _glob_search_cmd(
            pattern, target, no_ignore=no_ignore, timeout_s=_GREP_TIMEOUT, order=order,
            skip_base=_search_skip_name(path), limit=limit,
        )
        data = await _tool_exec(user_id, host_id, cmd, cwd, _GREP_TIMEOUT)
        notes.extend(_search_status(data, "glob"))
        out, clipped = _strip_connector_clip(str(data.get("out") or ""), bool(data.get("clipped")))
        out = _reroot_lines(out, target)
        if clipped:
            notes.append(_clip_note("glob"))
        strip_root = ""
        probed = True
    rec = {
        "name": "glob",
        "status": "done",
        "host": alias,
        "path": path,
        "pattern": pattern[:200],
        "truncated": bool(clipped or data.get("timeout") or data.get("timed_out") or data.get("exit") == 2),
    }
    text = _glob_result(out, root=strip_root, windows=windows, notes=notes, order=order, probed=probed, limit=limit,
                        budget=_CODE_SEARCH_OUT_CHARS if code else _SEARCH_OUT_CHARS, trace=rec)
    rec["preview"] = text[:800]
    return _label(alias, text or "(no matches)"), rec


_mutation_locks: weakref.WeakValueDictionary = weakref.WeakValueDictionary()


def _canonical_path(host_id, path: str, *, windows: bool) -> str:
    """Same file, same key: ~/x and /home/u/x collide once the home is known."""
    home = _host_homes.get(int(host_id))
    if windows:
        if home and re.match(r"^[A-Za-z]:\\", home) and (path == "~" or path.startswith("~\\")):
            path = home.rstrip("\\") + path[1:]
        return ntpath.normcase(path)
    if home:
        for prefix in ("~", "$HOME"):
            if path == prefix or path.startswith(prefix + "/"):
                return home + path[len(prefix):]
    return path


_instruction_writers: dict[tuple, asyncio.Task] = {}


@contextlib.asynccontextmanager
async def instruction_edit(user_id, host_id):
    """The Context editor checks the revision before it knows which instruction
    file to write. Hold one lock for all the host's instruction names, including
    when the editor calls back into write_file in the same task."""
    key = (user_id, host_id, None)
    task = asyncio.current_task()
    if _instruction_writers.get(key) is task:
        yield
        return
    async with _mutation_locks.setdefault(key, asyncio.Lock()):
        _instruction_writers[key] = task
        try:
            yield
        finally:
            _instruction_writers.pop(key, None)


def _mutation_lock(user_id, host_id, path, *, windows):
    if (ntpath if windows else posixpath).basename(path).lower() in _AGENTS_BASENAMES:
        return instruction_edit(user_id, host_id)
    key = (user_id, host_id, _canonical_path(host_id, path, windows=windows))
    return _mutation_locks.setdefault(key, asyncio.Lock())


def _serialize_file_mutation(fn):
    @functools.wraps(fn)
    async def wrapped(user_id, host_id, alias, args, root, *, windows=False, **kwargs):
        path = _confine(str(args.get("path") or ""), root, windows=windows)
        async with _mutation_lock(user_id, host_id, path, windows=windows):
            budget = None if await _is_agent(user_id, host_id) else _SFTP_MUTATION_S
            try:
                async with asyncio.timeout(budget):
                    return await fn(user_id, host_id, alias, args, root, windows=windows, **kwargs)
            except TimeoutError as exc:
                if budget is None:
                    raise
                raise WorkspaceError(f"{path}: SSH write timed out; outcome unknown. Read it before retrying.") from exc
    return wrapped


async def _agent_mkdir_parent(user_id, host_id, path: str, *, windows: bool) -> bool:
    from .permissions import in_fuse_temp

    parent = (ntpath if windows else posixpath).dirname(path)
    if in_fuse_temp(parent, windows):
        return await _make_fuse_temp_dir(user_id, host_id, parent, windows=windows)
    if windows:
        cmd = (
            f"$p = {_ps_path_expr(path)}\n"
            "New-Item -ItemType Directory -Force -Path (Split-Path -Parent $p) | Out-Null\n"
        )
    else:
        cmd = f"p={_quote_host_path(path)}\nmkdir -p -- \"$(dirname -- \"$p\")\"\n"
    try:
        data = await _agent_call(user_id, host_id, "exec", {"cwd": "~", "cmd": cmd, "timeout_ms": 8000}, 12)
    except WorkspaceError:
        return False
    return bool(data.get("ok"))


def _write_receipt(path: str, size: int, *, existed: bool | None, old_size=None) -> str:
    """No read is required before an overwrite, so the receipt says one
    happened and how big the replaced file was: a clobber is visible."""
    if existed is False:
        return f"created {path} ({size} bytes)"
    if existed and isinstance(old_size, int):
        return f"overwrote {path} ({size} bytes; was {old_size} bytes)"
    return f"{'overwrote' if existed else 'wrote'} {path} ({size} bytes)"


def _mutation_receipt(data):
    # A bad or legacy receipt is not a failed mutation. Never retry it.
    try:
        receipt = json.loads(data.get("out") or "")
    except (ValueError, TypeError, RecursionError):
        return {}
    return receipt if isinstance(receipt, dict) else {}


@_serialize_file_mutation
async def _write(user_id, host_id, alias, args, root, *, windows: bool = False):
    _require(args, "path", "content")
    if not isinstance(args["path"], str) or not args["path"]:
        raise WorkspaceError("path must be a nonempty string")
    path = _confine(str(args.get("path") or ""), root, windows=windows)
    if not isinstance(args.get("content"), str):
        raise WorkspaceError("content must be a string")
    content = args.get("content") or ""
    if "\x00" in content:
        raise WorkspaceError("content must be text without NUL bytes")
    size = len(content.encode("utf-8"))
    if size > 400_000:
        raise WorkspaceError("content exceeds 400000 UTF-8 bytes; split the write")
    expected_sha256 = args.get("_expected_sha256")
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        expected_sha256 = None
    if await _is_agent(user_id, host_id):
        existed = old_size = None
        from .permissions import in_fuse_temp

        receipt_requested = _file_protocol(user_id, host_id)
        payload = {"path": path, "content": content}
        if receipt_requested:
            payload["receipt"] = True
        # Fuse temp directories still need the private-parent ownership checks.
        probe = not receipt_requested or in_fuse_temp(path, windows) or expected_sha256 is not None
        info = await _agent_probe_file(user_id, host_id, path, windows=windows) if probe else None
        if info is not None:
            if info.get("kind") == "dir":
                raise WorkspaceError(f"{path} is a directory, not a file. Pass a file path.")
            existed = info.get("kind") == "file"
            old_size = info.get("size")
            if info.get("parent") == "dmiss":
                await _agent_mkdir_parent(user_id, host_id, path, windows=windows)
        if expected_sha256 is not None:
            if expected_sha256 == hashlib.sha256(b"").hexdigest():
                if info is None or info.get("kind") != "file" or info.get("size") != 0:
                    raise _changed_during_edit(path)
            else:
                current, _ = await _read_raw(user_id, host_id, alias, {"path": path}, root, windows=windows, max_chars=_RAW_READ_MAX)
                if hashlib.sha256(current.encode("utf-8", "surrogatepass")).hexdigest() != expected_sha256:
                    raise _changed_during_edit(path)

        async def attempt() -> dict:
            try:
                return await _agent_call(user_id, host_id, "write", payload, 45)
            except WorkspaceError as exc:
                if exc.detail == "payload too large":
                    raise WorkspaceError(
                        "content exceeds the connector transport limit (900000 bytes); "
                        "split the write or apply it with run_terminal_command"
                    ) from exc
                raise

        data = await attempt()
        if not data.get("ok"):
            base = _agent_error(data, "write failed")
            refined = await _refine_mutation_error(data, base, user_id, host_id, path, windows=windows, write=True)
            # Nothing was written when the parent is missing; creating it and
            # writing once more is not a blind retry of an uncertain mutation.
            if refined.detail.startswith("parent directory does not exist") and await _agent_mkdir_parent(
                user_id, host_id, path, windows=windows
            ):
                data = await attempt()
                if not data.get("ok"):
                    raise await _refine_mutation_error(
                        data, _agent_error(data, "write failed"), user_id, host_id, path, windows=windows, write=True
                    )
            else:
                raise refined
        if receipt_requested:
            result = _mutation_receipt(data)
            if type(result.get("existed")) is bool:
                existed = result["existed"]
                old_size = result.get("old_size") if type(result.get("old_size")) is int else None
        receipt = _write_receipt(path, size, existed=existed, old_size=old_size)
        return _label(alias, receipt), {"name": "write_file", "status": "done", "host": alias, "path": path}
    lease = await _sftp(user_id, host_id)
    async with lease as sftp:
        path = await _sftp_expand_home(sftp, path, int(host_id))
        try:
            attrs = await sftp.lstat(path)
        except Exception as exc:
            if _sftp_transport_error(exc):
                raise
            if not _sftp_missing(exc):
                raise _sftp_error(exc, path, "write") from exc
            attrs = None
        if attrs is not None and stat.S_ISLNK(attrs.permissions or 0):
            raise WorkspaceError("write target must be a regular file (not a symlink or directory)")
        expected = _sftp_version(attrs) if attrs is not None else _ABSENT
        prior = None
        if expected_sha256 is not None:
            if attrs is None or not stat.S_ISREG(attrs.permissions or 0):
                raise _changed_during_edit(path)
            if getattr(attrs, "size", 0) and attrs.size > _REPLACE_FILE_MAX:
                raise _changed_during_edit(path)
            async with asyncio.timeout(30):
                async with _sftp_handle(sftp, path, "rb") as handle:
                    prior = await handle.read(_REPLACE_FILE_MAX + 1)
            if hashlib.sha256(prior).hexdigest() != expected_sha256:
                raise _changed_during_edit(path)
        data = content.encode()
        try:
            await _sftp_publish(user_id, host_id, sftp, path, data, attrs=attrs, expected=expected, prior=prior)
        except WorkspaceError as exc:
            if attrs is not None or not exc.detail.startswith("parent directory"):
                raise
            from .permissions import in_fuse_temp

            parent = posixpath.dirname(path)
            if not windows and in_fuse_temp(parent, False):
                await _make_fuse_temp_dir(user_id, host_id, parent, windows=False)
            else:
                try:
                    await sftp.makedirs(parent, exist_ok=True)
                except Exception as mk_exc:
                    raise _sftp_error(mk_exc, parent, "create directory") from mk_exc
            await _sftp_atomic_write(sftp, path, data, expected=expected)
    receipt = _write_receipt(path, size, existed=attrs is not None, old_size=getattr(attrs, "size", None))
    return _label(alias, receipt), {"name": "write_file", "status": "done", "host": alias, "path": path}


def _prepare_ssh_edit(path, data, edits, kept, total):
    if len(data) > _REPLACE_FILE_MAX:
        raise WorkspaceError(_too_large_edit())
    if isinstance(data, bytes) and b"\x00" in data:
        raise WorkspaceError("file is not UTF-8 text (contains NUL bytes); apply the change with run_terminal_command")
    try:
        text = data.decode() if isinstance(data, bytes) else str(data)
    except UnicodeDecodeError:
        raise WorkspaceError("file is not UTF-8 text; apply the change with run_terminal_command") from None
    updated = text
    count = 0
    for number, (old, new, replace_all) in zip(kept, edits):
        try:
            step, n = _apply_replace(updated, old, new, replace_all, max_bytes=_REPLACE_FILE_MAX)
        except WorkspaceError as exc:
            detail = exc.detail
            if detail.startswith("old_string not found"):
                detail += _closest_match(updated, old) or _NO_CLOSE_MATCH
            if total > 1:
                detail = f"edit {number} of {total}: {detail}\nNo edits were applied."
            raise WorkspaceError(detail) from None
        updated = step
        count += n
    encoded = updated.encode()
    if len(edits) == 1:
        old, new, _a = edits[0]
        snippet = _edit_snippet(text, updated, old, new)
        preview = _replace_preview(path, *_whole_lines(text, old, new), count, start=_edit_first_line(text, old, new))
    else:
        snippet = _multi_diff(path, text, updated)
        preview = snippet[:800]
    return encoded, count, snippet, preview


@_serialize_file_mutation
async def _replace(user_id, host_id, alias, args, root, *, windows: bool = False):
    """No prior read is required: old_string is matched against the file as
    it is now, which is a stricter freshness check than any read record."""
    _require(args, "path")
    if not isinstance(args["path"], str) or not args["path"]:
        raise WorkspaceError("path must be a nonempty string")
    path = _confine(str(args.get("path") or ""), root, windows=windows)
    edits, skipped = _parse_edits(args)
    multi = "edits" in args
    total = len(edits) + len(skipped)
    kept = [n for n in range(1, total + 1) if n not in skipped]
    skip_note = (f"\n(Skipped edit{'s' if len(skipped) > 1 else ''} {', '.join(map(str, skipped))} of {total}: "
                 "its old_string and new_string are identical.)" if skipped else "")
    expected_sha256 = args.get("_expected_sha256")
    if not isinstance(expected_sha256, str) or len(expected_sha256) != 64:
        expected_sha256 = None
    if await _is_agent(user_id, host_id):
        if expected_sha256 is not None:
            current, _ = await _read_raw(user_id, host_id, alias, {"path": path}, root, windows=windows, max_chars=_RAW_READ_MAX)
            if hashlib.sha256(current.encode("utf-8", "surrogatepass")).hexdigest() != expected_sha256:
                raise _changed_during_edit(path)
        if multi and len(edits) > 1 and not await _connector_supports(user_id, host_id, "multi_edit"):
            raise await _outdated_connector(user_id, host_id, "Several edits in one call")
        payload: dict = {"path": path}
        if _file_protocol(user_id, host_id):
            payload["receipt"] = True
        if multi and len(edits) > 1:
            payload["edits"] = [{"old_string": o, "new_string": n, "replace_all": a} for o, n, a in edits]
        else:
            old, new, replace_all = edits[0]
            payload.update(old=old, new=new, replace_all=replace_all)
        try:
            data = await _agent_call(user_id, host_id, "replace", payload, 45)
        except WorkspaceError as exc:
            if exc.detail == "payload too large":
                raise WorkspaceError(
                    "old_string/new_string exceeds the connector transport limit (900000 bytes); "
                    "use a smaller old_string with less context or apply the change "
                    "with run_terminal_command"
                ) from exc
            raise
        error = str(data.get("error") or "").strip().lower()
        if "edits" not in payload and not payload.get("receipt"):
            old, new, replace_all = edits[0]
            if not data.get("ok") and "not found" in error and "\r" not in old and "\n" in old:
                # Legacy connectors match bytes exactly while read_file strips \r,
                # so a CRLF file can never match an LF-only old_string built from
                # read output. Confirm the file's line endings from a raw page and
                # retry the same atomic replace once, CRs restored.
                sample = await _agent_read_sample(user_id, host_id, path)
                if "\r\n" in sample:
                    data = await _agent_call(
                        user_id,
                        host_id,
                        "replace",
                        {
                            "path": path,
                            "old": old.replace("\n", "\r\n"),
                            "new": new.replace("\r\n", "\n").replace("\n", "\r\n"),
                            "replace_all": replace_all,
                        },
                        45,
                    )
                    error = str(data.get("error") or "").strip().lower()
        if data.get("ok"):
            count = len(edits)
            if payload.get("receipt"):
                result = _mutation_receipt(data)
                if type(result.get("count")) is int and result["count"] > 0:
                    count = result["count"]
                fresh = result.get("sample") if isinstance(result.get("sample"), str) else ""
            else:
                match = re.search(r"(\d+)\s+replacement", str(data.get("out") or ""))
                if match:
                    count = int(match.group(1))
                fresh = await _agent_read_sample(user_id, host_id, path)
            starts: list[int | None] = []
            snippet = ""
            for _o, n, _a in edits:
                snip, start = _post_edit_snippet(fresh, n) if fresh else ("", None)
                starts.append(start)
                if snip and not snippet:
                    snippet = snip
            diff = "\n".join(
                _replace_preview(path, *reversed(_whole_lines(fresh if s is not None else "", n, o)), 1, start=s)
                for (o, n, _a), s in zip(edits, starts)
            )
            preview = diff[:800]
            head = f"updated {path} ({count} replacement{'s' if count != 1 else ''}"
            head += f" from {len(edits)} edits)" if multi and len(edits) > 1 else ")"
            # Like the SSH path: one edit shows its numbered lines, several
            # show the whole diff. The 800-char preview is for the UI only.
            if snippet and len(edits) == 1:
                head += ("; first edit:" if count > 1 else ":") + "\n" + snippet
            else:
                head += ":\n" + (diff if len(diff) <= 4000 else diff[:4000] + "\n… (diff clipped)")
            return _label(alias, head + skip_note), {
                "name": "search_replace",
                "status": "done",
                "host": alias,
                "path": path,
                "preview": preview,
            }
        # A failed/uncertain mutation must never be retried as a whole-file write.
        base = _agent_error(data, "replace failed")
        said = str(data.get("error") or "").strip().rstrip(".")
        # The connector's terse edit errors, told the way the SSH path tells them.
        if "file does not exist" in error:
            base = WorkspaceError(f"{path} does not exist. Use write_file to create it.")
        elif "changed during edit" in error:
            base = _changed_during_edit(path)
        elif "regular file" in error:
            base = WorkspaceError(f"{path} is not a regular file; search_replace edits text files only.")
        elif "not unique" in error:
            base = WorkspaceError(f"{said}. Include more surrounding context lines, or pass replace_all=true.",
                                  extra=dict(getattr(base, "extra", None) or {}))
        elif "not found" in error and "edit " not in error and not any("\r" in o for o, _n, _a in edits):
            base = WorkspaceError(
                _NOT_FOUND_HINT + " This file may use CRLF line endings that read_file hides.",
                extra=dict(getattr(base, "extra", None) or {}),
            )
        if "not found" in error:
            hint = await _connector_closest_match(user_id, host_id, path, edits, error) or _NO_CLOSE_MATCH
            base = WorkspaceError(base.detail + hint, extra=dict(getattr(base, "extra", None) or {}))
        raise _renumbered(await _refine_mutation_error(data, base, user_id, host_id, path, windows=windows, write=False),
                          kept, total)
    lease = await _sftp(user_id, host_id)
    async with lease as sftp:
        path = await _sftp_expand_home(sftp, path, int(host_id))
        try:
            attrs = await sftp.lstat(path)
        except Exception as exc:
            if _sftp_transport_error(exc):
                raise
            raise _sftp_error(exc, path, "edit") from exc
        if not stat.S_ISREG(getattr(attrs, "permissions", 0) or 0):
            if stat.S_ISDIR(getattr(attrs, "permissions", 0) or 0):
                raise WorkspaceError("target is a directory, not a file")
            if stat.S_ISLNK(getattr(attrs, "permissions", 0) or 0):
                raise WorkspaceError("write target must be a regular file (not a symlink or directory)")
            raise WorkspaceError("edit target must be a regular file")
        expected = _sftp_version(attrs)
        if getattr(attrs, "size", 0) and attrs.size > _REPLACE_FILE_MAX:
            raise WorkspaceError(_too_large_edit())
        try:
            async with asyncio.timeout(30):
                async with _sftp_handle(sftp, path, "rb") as handle:
                    data = await handle.read(_REPLACE_FILE_MAX + 1)
        except TimeoutError:
            raise
        except Exception as exc:
            if _sftp_transport_error(exc):
                raise
            raise _sftp_error(exc, path, "edit") from exc
        if expected_sha256 is not None and hashlib.sha256(data).hexdigest() != expected_sha256:
            raise _changed_during_edit(path)
        encoded, count, snippet, preview = await asyncio.to_thread(_prepare_ssh_edit, path, data, edits, kept, total)
        await _sftp_publish(user_id, host_id, sftp, path, encoded, attrs=attrs, expected=expected, prior=data)
    label = f"updated {path} ({count} replacement{'s' if count != 1 else ''}"
    label += f" from {len(edits)} edits)" if len(edits) > 1 else ")"
    if snippet:
        if len(edits) > 1:
            label += ":\n" + snippet
        else:
            label += ("; first edit:" if count > 1 else ":") + "\n" + snippet
    return _label(alias, label + skip_note), {
        "name": "search_replace",
        "status": "done",
        "host": alias,
        "path": path,
        "preview": preview,
    }


async def project_marker_root(user_id, host_id, path: str, cwd: str, windows: bool) -> str:
    """An optional probe after a successful write. Never hold a DB lock across it."""
    folder = project_roots.remote(path, windows).parent
    dirs = project_roots.candidates(folder, cwd, windows)[:16]
    if len(dirs) < 2:
        return ""
    try:
        command = project_roots.marker_command(dirs, windows)
        async with asyncio.timeout(3):
            result = await _run_remote(user_id, host_id, command, "", 2, rate=False, login=False)
        index = int(result.stdout.strip())
        if result.exit_status == 0 and 0 <= index < len(dirs):
            return dirs[index].as_posix()
    except Exception:
        logger.debug("Project marker probe unavailable on host %s", host_id, exc_info=True)
    return ""


async def _probe_instruction_names(user_id, host_id, root, windows):
    """A capped listing cannot rule out any higher-priority instruction file."""
    if await _is_agent(user_id, host_id):
        # Probe in priority order in a single shell, without reading any file.
        if windows:
            names = ",".join(map(_ps_literal, AGENTS_FILENAMES))
            cmd = (f"foreach ($n in @({names})) {{ "
                   "if (Test-Path -LiteralPath $n -PathType Leaf -ErrorAction Stop) { $n; exit 0 } }; 'missing'")
        else:
            names = shlex.join(AGENTS_FILENAMES)
            cmd = f'for n in {names}; do if [ -f "$n" ]; then echo "$n"; exit 0; fi; done; echo missing'
        result = await _agent_call(user_id, host_id, "exec", {"cwd": _agent_cwd(root), "cmd": cmd, "timeout_ms": 8000}, 12)
        name = str(result.get("out") or "").strip()
        if not result.get("ok") or name not in (*AGENTS_FILENAMES, "missing"):
            raise WorkspaceError("could not verify project instructions")
        return "" if name == "missing" else name
    else:
        async with await _sftp(user_id, host_id) as sftp:
            folder = await _sftp_expand_home(sftp, root or "~", int(host_id))
            for name in AGENTS_FILENAMES:
                try:
                    attrs = await sftp.lstat(posixpath.join(folder, name))
                except Exception as exc:
                    if not _sftp_missing(exc):
                        raise
                else:
                    if not stat.S_ISDIR(getattr(attrs, "permissions", 0) or 0):
                        return name
    return ""


async def load_project_agents(user_id, bound_host_id, bound_cwd: str = "", report: dict | None = None) -> tuple[str, str]:
    """Read AGENTS.md (or agent.md / CLAUDE.md) from a bound project root. Never raises.

    A transient failure serves the last confirmed body. report, when given,
    receives a UI-facing reason: loaded / missing / locked / host.
    """
    if not bound_host_id:
        return "", ""
    key = (int(user_id), int(bound_host_id), posixpath.normpath(bound_cwd or ""))
    now = time.monotonic()
    hit = _agents_cache.get(key)
    if hit and hit[0] > now:
        if report is not None:
            report["reason"] = hit[3]
        return str(hit[1] or ""), str(hit[2] or "")
    try:
        row = await asyncio.to_thread(resolve_host_row, user_id, None, bound_host_id)
    except (WorkspaceError, VaultLocked) as exc:
        reason = "locked" if isinstance(exc, VaultLocked) or "vault" in str(exc).lower() else "host"
        if report is not None:
            report["reason"] = reason
        return _agents_fail(key, now, reason)
    with host_scope(row):
        return await _load_instructions(user_id, row, host_root(row, bound_host_id, bound_cwd), key, now, report)


async def _load_instructions(user_id, row, root, key, now, report):
    alias, host_id, windows = _row_alias(row), _row_id(row), _is_windows_row(row)
    try:
        async with asyncio.timeout(15):
            listing, rec = await _list(user_id, host_id, alias, {"path": "."}, root, windows=windows)
            chosen = pick_agents_name(listing_names(listing, rec))
            if rec.get("truncated") and chosen != AGENTS_FILENAMES[0]:
                chosen = await _probe_instruction_names(user_id, host_id, root, windows) or chosen
    except VaultLocked:
        if report is not None:
            report["reason"] = "locked"
        return _agents_fail(key, now, "locked")
    except (WorkspaceError, Exception) as exc:
        reason = "locked" if "vault" in str(exc).lower() else "host"
        if report is not None:
            report["reason"] = reason
        return _agents_fail(key, now, reason)
    listing_rec = rec if isinstance(rec, dict) else {}
    if listing_rec.get("status") == "error":
        # A failed listing is not evidence the file is gone.
        if report is not None:
            report["reason"] = "host"
        return _agents_fail(key, now, "host")
    if chosen:
        # This read bypasses the permission gate, so an instruction file that
        # is a symlink out of the project (e.g. to ~/.ssh/id_ed25519) is
        # treated as absent rather than loaded into the system prompt.
        join, sep = (ntpath.join, "\\") if windows else (posixpath.join, "/")
        real, real_root = await _realpaths(user_id, host_id, [join(root or "~", chosen), root or "~"])
        if not real or not real_root:
            if report is not None:
                report["reason"] = "host"
            return _agents_fail(key, now, "host")
        if windows:
            real, real_root = ntpath.normcase(real), ntpath.normcase(real_root)
        if not (real == real_root or real.startswith(real_root.rstrip(sep) + sep)):
            chosen = ""
    if not chosen:
        # A successful listing with no instruction file is a confirmed
        # absence, not a failure: drop any sticky body instead of resurrecting
        # deleted instructions.
        _agents_last_good.pop(key, None)
        _agents_cache_put(key, now + 45, "", "", "missing")
        if report is not None:
            report["reason"] = "missing"
        return "", ""
    body = ""
    offset = 1
    rec = {}
    try:
        # Read one extra character to detect truncation.
        while len(body) <= AGENTS_MAX:
            try:
                labeled, rec = await _read(
                    user_id, host_id, alias, {"path": chosen, "offset": offset, "limit": _READ_MAX_LINES}, root,
                    windows=windows, max_chars=AGENTS_MAX + 1, raw=True, continuation=rec.get("continuation"),
                )
                if isinstance(rec, dict) and rec.get("status") == "error":
                    raise WorkspaceError(rec.get("error") or "read failed")
            except WorkspaceError as exc:
                # A file of exactly N full pages: the page after it is EOF.
                if offset > 1 and "beyond the end of the file" in str(exc):
                    break
                raise
            chunk = unlabel_host(alias, labeled)
            if body and chunk and not body.endswith("\n"):
                body += "\n"
            body += chunk
            next_offset = rec.get("next_offset") if isinstance(rec, dict) else None
            if next_offset is None:
                break
            offset = next_offset
    except Exception as exc:
        reason = "locked" if isinstance(exc, VaultLocked) or "vault" in str(exc).lower() else "host"
        if report is not None:
            report["reason"] = reason
        return _agents_fail(key, now, reason)
    if len(body) > AGENTS_MAX:
        # Whole lines, and where the rest starts, so the model can read it itself.
        head = body[:AGENTS_MAX - 120]
        cut = head.rfind("\n")
        head = head[:cut + 1] if cut > 0 else head
        line = head.count("\n") + 1
        body = head.rstrip("\n") + f"\n[Project instructions truncated: read_file {chosen} offset={line} for the rest]"
    else:
        body = body.strip()
    if not body:
        _agents_last_good.pop(key, None)
        _agents_cache_put(key, now + 45, "", "", "missing")
        if report is not None:
            report["reason"] = "missing"
        return "", ""
    _agents_cache_put(key, now + 90, chosen, body, "loaded")
    if len(_agents_last_good) > 256:
        _agents_last_good.clear()
    _agents_last_good[key] = (chosen, body)
    if report is not None:
        report["reason"] = "loaded"
    return chosen, body
