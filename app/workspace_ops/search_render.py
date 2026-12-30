"""Rendering and normalization of search results: exit classification,
connector-clip handling, secret filtering, and model-facing output packing.

Moved verbatim from app/workspace.py (see sourcemap in the work dir); the
facade imports these back as its stable surface.
"""
from __future__ import annotations

import fnmatch
import json
import ntpath
import posixpath
import re

from .common import WorkspaceError, _agent_error, _first_lines, _pipe_ok_exit
from .search_cmds import _GLOB_MAX_PATHS, _GREP_MAX_LINES, _GREP_TIMEOUT


_CONNECTOR_CLIP = "[fuse-agent: output truncated]"


# Model-visible budget for grep/glob/list output. Stays under the runtime's
# per-result clip (chat_runtime.TOOL_RESULT_CHARS) so footers always survive.
_SEARCH_OUT_CHARS = 20_000
# run_code's searches (workspace._grep, _glob code=True): its code filters them, and this stays under the
# connector's transport budget (agent_hub.RESULT_CHARS).
_CODE_SEARCH_OUT_CHARS = 200_000


_SEARCH_LINE_CHARS = 500


_GREP_MODES = ("content", "files_with_matches", "count")


def _render_grep_output(out: str) -> str:
    """Older connectors return raw `rg --json` events. Re-render as path:line:text."""
    text = out or ""
    if not text.lstrip().startswith('{"type"'):
        return text
    rows: list[str] = []
    for line in text.split("\n"):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict) or event.get("type") != "match":
            continue
        data = event.get("data") if isinstance(event.get("data"), dict) else {}
        path_obj = data.get("path")
        path_text = ""
        if isinstance(path_obj, dict):
            path_text = str(path_obj.get("text") or "")
        elif isinstance(path_obj, str):
            path_text = path_obj
        lines_obj = data.get("lines")
        body = ""
        if isinstance(lines_obj, dict):
            body = str(lines_obj.get("text") or "")
        elif isinstance(lines_obj, str):
            body = lines_obj
        body = body.rstrip("\n")
        line_number = data.get("line_number")
        if line_number:
            rows.append(f"{path_text}:{line_number}:{body}")
        else:
            rows.append(f"{path_text}:{body}")
    return "\n".join(rows) if rows else text


def _reroot_lines(out: str, prefix: str) -> str:
    """Results of a directory search print as ./rel; put the searched
    directory back in front so paths stay relative to the project root (or
    absolute outside it), the form read_file accepts."""
    if not out or prefix in ("", "."):
        return out
    head = prefix.rstrip("/") + "/"
    return "\n".join(head + line[2:] if line.startswith("./") else line for line in out.split("\n"))


def _filter_grep_include(out: str, include: str) -> str:
    if not include or not out:
        return out
    rows: list[str] = []
    for line in out.split("\n"):
        loc = re.split(r":\d+:", line, maxsplit=1)[0].replace("\\", "/")
        name = loc.rsplit("/", 1)[-1]
        if fnmatch.fnmatch(name, include) or fnmatch.fnmatch(loc, include):
            rows.append(line)
    return "\n".join(rows)


def _search_status(data: dict, op: str) -> list[str]:
    """Classify a grep/glob exit. Returns notes for a usable (possibly partial)
    result; raises for a real failure. rg and grep exit 2 whenever any file is
    unreadable even though they printed valid matches — that is a partial
    success, not an error."""
    code = data.get("exit")
    out = str(data.get("out") or "")
    err = str(data.get("err") or "")
    detail = f"{err}\n{data.get('error') or ''}"
    if data.get("timed_out"):
        return [
            f"({op} timed out after {_GREP_TIMEOUT}s; results are partial. Narrow path, include, or pattern.)"
        ]
    if _pipe_ok_exit(code, detail):
        return []
    if code == 2 and out.strip():
        first = _first_lines(err, n=1, cap=200)
        return [f"(some files could not be searched{': ' + first if first else ''})"]
    raise _agent_error(
        {"exit": code, "err": err, "out": out, "error": data.get("error") or "exit"},
        f"{op} failed",
    )


def _strip_connector_clip(out: str, clipped: bool) -> tuple[str, bool]:
    """Drop a connector's truncation marker and the partial line before it.

    The marker is not a result: left in place it reads as a match line. The
    connector only ever appends it on its own line, so the same text inside a
    matched line (a file that mentions it) is content, not a clip."""
    text = (out or "").rstrip("\n")
    if ("\n" + text).endswith("\n" + _CONNECTOR_CLIP):
        text = text[: -len(_CONNECTOR_CLIP)]
    elif not clipped:
        return out or "", False
    text = text.rstrip("\n")
    text = text.rsplit("\n", 1)[0] if "\n" in text else ""
    return text, True


def _clip_note(op: str) -> str:
    return (
        f"({op} output hit the connector's output limit; results are partial. Lower max_matches, "
        "use output_mode files_with_matches, or narrow the pattern or path.)"
        if op == "grep"
        else f"({op} output hit the connector's output limit; results are partial. Narrow the pattern or path.)"
    )


def _search_target(path: str, root: str, *, windows: bool) -> tuple[str, str]:
    """(cwd, target) so the host prints paths relative to the project root,
    which read_file and search_replace accept directly. A target outside the
    root is searched by its own path and printed as such."""
    if not root:
        return "", path
    sep = "\\" if windows else "/"
    norm = (lambda p: p.lower()) if windows else (lambda p: p)
    if windows:
        # Project roots are stored with / (C:/proj); confined paths use \.
        root = root.replace("/", "\\")
    base = root.rstrip(sep) if root.rstrip(sep) else root
    if norm(path.rstrip(sep) or path) == norm(base):
        return root, "."
    prefix = base + sep if not base.endswith(sep) else base
    if norm(path).startswith(norm(prefix)):
        return root, path[len(prefix):] or "."
    return root, path


def _relative_line(line: str, root: str, *, windows: bool) -> str:
    """Strip './' and a root prefix from a result line (native Windows output)."""
    if line.startswith("./"):
        line = line[2:]
    elif line.startswith(".\\"):
        line = line[2:]
    if root:
        sep = "\\" if windows else "/"
        prefix = (root.replace("/", "\\") if windows else root).rstrip(sep) + sep
        if (line.lower() if windows else line).startswith(prefix.lower() if windows else prefix):
            line = line[len(prefix):]
    return line


# A content line is path:N:text (match) or path-N-text (context). Either
# separator can also sit inside the file name or the text, so every place
# one fits is a possible end of the path.
_GREP_LINE_SPLIT = re.compile(r"(?=([:-])([0-9]{1,12})\1)")


def _grep_line_parses(line: str) -> list[tuple[str, int, bool]]:
    """Every (path, line number, is_match) reading of a content line."""
    return [(line[:m.start()], int(m.group(2)), m.group(1) == ":") for m in _GREP_LINE_SPLIT.finditer(line) if m.start()]


def _grep_line_paths(line: str, mode: str = "content") -> list[str]:
    """Every path the line may belong to; a secret check must test them all."""
    if mode == "files_with_matches":
        return [line]
    if mode == "count":
        return [line.rsplit(":", 1)[0]]
    return [path for path, _n, _m in _grep_line_parses(line)] or [line.split(":", 1)[0]]


def _grep_match_flags(lines: list[str]) -> list[bool]:
    """Which content lines are matches. A context block is one file on
    consecutive line numbers, so the reading that continues a neighbour's
    (same path, line number one apart) is the true one; '--' parses as
    nothing and ends a block. A line with no such neighbour is a match:
    context never prints without its match next to it."""
    parses = [_grep_line_parses(line) for line in lines]
    flags: list[bool] = []
    for i, own in enumerate(parses):
        near = {(p, n + 1) for p, n, _m in parses[i - 1]} if i else set()
        if i + 1 < len(parses):
            near |= {(p, n - 1) for p, n, _m in parses[i + 1]}
        pick = [c for c in own if (c[0], c[1]) in near] or [c for c in own if c[2]] or own
        flags.append(bool(pick) and pick[0][2])
    return flags


def _grep_block_end(rows: list[str], last_match: int) -> int:
    """Where the block of the last match ends. A '--', another file or a gap
    in the line numbers ends it: not every host prints a '--' between files.
    A line with no number (rg's note on a binary file) belongs to the one
    before it. Without a match (-1) there is no block to keep."""
    if last_match < 0:
        return 0
    near: set[tuple[str, int]] = set()
    for i in range(last_match, len(rows)):
        here = {(p, n) for p, n, _m in _grep_line_parses(rows[i])}
        if rows[i] == "--" or (near and here and not near & here):
            return i
        if here:
            near = {(p, n + 1) for p, n in here}
    return len(rows)


def _format_search_lines(
    out: str,
    *,
    root: str,
    windows: bool,
    grep: bool,
    hide_secrets: bool,
    cap_lines: int,
    mode: str = "content",
    probed: bool = False,
) -> tuple[list[str], int, bool]:
    """Normalize raw result lines. Returns (lines, hidden_secret_count, more).

    For grep content output with context, only match lines (path:N:) count
    toward cap_lines; context (path-N-) and '--' separators ride along.
    At most cap_lines results are kept. probed: the host was asked for one
    result (and one context line) past the cap, so more means one arrived;
    otherwise a full cap may be partial."""
    from ..permissions import is_secret_path

    # Only "\n" ends a result. splitlines() also splits at a CR, form feed or
    # U+2028 inside the text, and the rest would have no path to withhold it by.
    raw_lines = (out or "").split("\n")
    if not raw_lines[-1]:
        raw_lines.pop()
    lines = [_relative_line(raw.rstrip("\r"), root, windows=windows) for raw in raw_lines if raw.strip()]
    content = grep and mode == "content"
    is_match = _grep_match_flags(lines) if content else [True] * len(lines)
    rows: list[str] = []
    hidden = 0
    matches = 0
    more = probed and content and len(raw_lines) > _GREP_MAX_LINES
    last_match = -1
    for line, match in zip(lines, is_match):
        if grep and line == "--":
            if rows and rows[-1] != "--":
                rows.append(line)
            continue
        if match and matches + hidden >= cap_lines:
            # rg -m counts per file and a context search's head cap is
            # lines: stop at cap_lines matches, without the leading
            # context already kept for this one.
            if content:
                del rows[_grep_block_end(rows, last_match):]
            more = True
            break
        if hide_secrets:
            locs = _grep_line_paths(line, mode) if grep else [line]
            if any(is_secret_path(ntpath.join(root, loc) if windows else posixpath.join(root, loc)) for loc in locs):
                if match:
                    hidden += 1
                continue
        if match:
            matches += 1
            last_match = len(rows)
        rows.append(line)
    while rows and rows[-1] == "--":
        rows.pop()
    if not probed:
        more = matches + hidden >= cap_lines
    return rows, hidden, more


def _pack_search_rows(rows: list[str], notes: list[str], *, budget: int = _SEARCH_OUT_CHARS) -> tuple[str, bool]:
    """Clip long lines, then pack whole rows. Report either kind of cut."""
    kept: list[str] = []
    used = 0
    clipped = False
    for row in rows:
        if len(row) > _SEARCH_LINE_CHARS:
            row = row[:_SEARCH_LINE_CHARS] + f"… [line clipped at {_SEARCH_LINE_CHARS} chars]"
            clipped = True
        cost = len(row) + 1
        if used + cost > budget:
            clipped = True
            break
        kept.append(row)
        used += cost
    if len(kept) < len(rows):
        notes = [f"(output clipped at {len(kept)} of {len(rows)} lines; narrow the pattern or path)", *notes]
    body = "\n".join(kept)
    if notes:
        body = (body + "\n" if body else "") + "\n".join(notes)
    return body, clipped


def _grep_mode_arg(args: dict) -> str:
    raw = str(args.get("output_mode") or "content").strip().lower()
    aliases = {"files": "files_with_matches", "files_with_match": "files_with_matches", "l": "files_with_matches", "c": "count"}
    mode = aliases.get(raw, raw)
    if mode not in _GREP_MODES:
        raise WorkspaceError("output_mode must be content, files_with_matches, or count")
    return mode


def _glob_order_arg(args: dict) -> str:
    raw = str(args.get("sort") or "path").strip().lower()
    order = {"mtime": "modified", "recent": "modified", "name": "path"}.get(raw, raw)
    if order not in ("path", "modified"):
        raise WorkspaceError("sort must be path or modified")
    return order


def _glob_result(
    out: str, *, root: str = "", windows: bool = False, notes: list[str] | None = None, order: str = "path",
    probed: bool = False, limit: int = _GLOB_MAX_PATHS, budget: int = _SEARCH_OUT_CHARS,
    trace: dict | None = None,
) -> str:
    rows, _hidden, more = _format_search_lines(
        out, root=root, windows=windows, grep=False, hide_secrets=False, cap_lines=limit, probed=probed,
    )
    rows = rows[:limit]
    if order == "path":
        rows = sorted(rows)
    notes = list(notes or [])
    if more and not any("timed out" in n for n in notes):
        which = "most recently modified" if order == "modified" else "first"
        partial = "results may be partial; " if not probed else ""
        notes.insert(0, f"(showing the {which} {limit} paths; {partial}narrow the pattern or path)")
    text, clipped = _pack_search_rows(rows, notes, budget=budget)
    if trace is not None and (more or clipped):
        trace["truncated"] = True
    return text
