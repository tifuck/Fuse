"""Read pages, diff previews, and edit application for read_file and
search_replace: numbered page rendering, unified diffs, edit parsing, and
exact text replacement. Pure text work: no transport, no state.

Moved verbatim from app/workspace.py (see sourcemap in the work dir); the
facade imports these back as its stable surface.
"""
from __future__ import annotations

import difflib
import itertools
import re
import time

from .common import WorkspaceError, _as_bool, _require


_READ_MAX_LINE = 2000
_REPLACE_FILE_MAX = 64 * 1024 * 1024  # whole-file edit ceiling (SSH + connector parity)


def _clip_read_line(line: str) -> str:
    if len(line) <= _READ_MAX_LINE:
        return line
    return line[:_READ_MAX_LINE] + f"... (line truncated to {_READ_MAX_LINE} chars)"


def _read_render(chunk: list[str], offset: int, *, total: int | None, more: bool, max_chars: int) -> str:
    """Render read output with 'N: ' line prefixes and continuation footers
    (the OpenCode/Claude Code convention). Long lines are truncated in place;
    the page stops at max_chars without cutting a line in half."""
    rows = []
    used = 0
    byte_cut = False
    for i, line in enumerate(chunk):
        row = f"{offset + i}: {_clip_read_line(line)}"
        cost = len(row.encode()) + bool(rows)
        if used + cost > max_chars:
            byte_cut = True
            break
        rows.append(row)
        used += cost
    body = "\n".join(rows)
    notes: list[str] = []
    if not chunk:
        notes.append("(End of file — 0 lines.)" if offset <= 1 else f"(No lines at offset {offset}.)")
    else:
        first, last = offset, offset + len(rows) - 1
        if byte_cut:
            if not rows:
                notes.append(f"(Output capped at {max_chars // 1024}KB. Use grep to inspect this long line.)")
            else:
                notes.append(
                    f"(Output capped at {max_chars // 1024}KB. Showing lines {first}-{last}. "
                    f"Use offset={last + 1} to continue.)"
                )
        elif more:
            of = f" of {total}" if total is not None else ""
            notes.append(f"(Showing lines {first}-{last}{of}. Use offset={last + 1} to continue.)")
        else:
            notes.append(f"(End of file — {total if total is not None else last} lines.)")
    return body + ("\n\n" + "\n".join(notes) if notes else "")


def _diff_sides(path: str) -> tuple[str, str]:
    """a/ b/ labels for relative paths; absolute paths are their own labels."""
    if path.startswith(("/", "\\", "~")) or re.match(r"^[A-Za-z]:[\\/]", path):
        return path, path
    return "a/" + path, "b/" + path


_HUNK_LINE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@$")


def _replace_preview(path: str, old: str, new: str, count: int, start: int | None = None) -> str:
    """Diff of one edit. With `start` (1-based file line of old_string) the
    hunk headers carry real file line numbers; without it there is no honest
    header, so only the +/- body is shown — never a fabricated @@ -1."""
    old_lines = str(old or "").splitlines()
    new_lines = str(new or "").splitlines()
    a_side, b_side = _diff_sides(path)
    diff = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=a_side,
            tofile=b_side,
            lineterm="",
            n=2,
        )
    )
    if not diff:
        return f"{count} replacement(s)"
    if start is None:
        body = "\n".join(ln for ln in diff[2:] if not ln.startswith("@@"))
    else:
        rows = []
        for ln in diff:
            m = _HUNK_LINE.match(ln)
            if m:
                o = f"{int(m.group(1)) + start - 1}" + (f",{m.group(2)}" if m.group(2) else "")
                n = f"{int(m.group(3)) + start - 1}" + (f",{m.group(4)}" if m.group(4) else "")
                ln = f"@@ -{o} +{n} @@"
            rows.append(ln)
        body = "\n".join(rows)
    if len(body) > 800:
        body = body[:797] + "…"
    return body


_WIDEN_MAX = 400


def _whole_lines(text: str, frag: str, other: str) -> tuple[str, str]:
    """Widen one edit to the whole lines it touches so its diff shows full
    lines, not a bare fragment. frag is located in text (old_string in the
    pre-edit file, or new_string in the post-edit file on the connector
    path); other is its counterpart. Returns (frag, other) widened alike; a
    miss, or a line too long to show, keeps the fragments."""
    text = text.replace("\r\n", "\n")
    at = text.find(frag) if frag else -1
    if at < 0:
        return frag, other
    start = text.rfind("\n", 0, at) + 1
    end = at + len(frag)
    if not frag.endswith("\n"):
        nl = text.find("\n", end)
        end = len(text) if nl < 0 else nl
    prefix, suffix = text[start:at], text[at + len(frag):end]
    if len(prefix) + len(suffix) > _WIDEN_MAX:
        return frag, other
    return prefix + frag + suffix, prefix + other + suffix


_NOT_FOUND_HINT = (
    "old_string not found. It must match the file exactly, including whitespace and "
    "indentation; do not include the 'N:' line-number prefix or the 'From host X:' "
    "label from read_file output."
)
_NO_CLOSE_MATCH = (
    "\nNo text close to old_string is in the file: read the lines you mean to change (read_file or grep) and "
    "copy old_string from that output."
)


def _eol_pattern(text: str, old: str, new: str) -> re.Pattern | None:
    """LF-only edit strings against a file with CRLF (or mixed) endings.

    read_file strips carriage returns from the lines it shows, so the model
    cannot reproduce them, and a file edited by LF tools can mix both. When
    the file has CRLF and both arguments are CR-free, each newline in
    old_string matches LF or CRLF — deterministic, never a fuzzy match.
    """
    if ("\n" not in old and "\n" not in new) or "\r" in old or "\r" in new or "\r\n" not in text:
        return None
    return re.compile(r"\r?\n".join(re.escape(part) for part in old.split("\n")))


def _find_old(text: str, old: str, new: str) -> int:
    """Offset of old_string's first match as _apply_replace sees it, or -1."""
    rx = _eol_pattern(text, old, new)
    if rx is None:
        return text.find(old)
    match = rx.search(text)
    return match.start() if match else -1


def _apply_replace(text: str, old: str, new: str, replace_all: bool, *,
                   max_bytes: int = _REPLACE_FILE_MAX) -> tuple[str, int]:
    """Exact replacement only; never guess at whitespace-sensitive source edits."""
    if not old:
        raise WorkspaceError("old_string is empty. Set it to the exact text to replace; use write_file to create a file")
    eol = _eol_pattern(text, old, new)
    count = text.count(old) if eol is None else sum(1 for _ in eol.finditer(text))
    if count == 0:
        hint = " This file uses CRLF line endings; match them or edit single lines." if "\r\n" in text else ""
        raise WorkspaceError(_NOT_FOUND_HINT + hint)
    if not replace_all:
        rx = eol or re.compile(re.escape(old))
        starts = [m.start() for m in itertools.islice(rx.finditer(text), 10)]
        step = 2 if old.startswith("\n") and text.startswith("\r\n", starts[0]) else 1
        if count == 1 and rx.search(text, starts[0] + step):
            count = 2  # overlapping occurrences (`aa` in `aaa`) are ambiguous too
    if count > 1 and not replace_all:
        at = [text.count("\n", 0, s) + 1 for s in starts]
        where = ", ".join(str(n) for n in at) + (", …" if count > len(at) else "")
        raise WorkspaceError(
            f"old_string is not unique ({count} occurrences, at lines {where}). Include more surrounding "
            "context lines, or pass replace_all=true."
        )

    def check_size(size: int) -> None:
        if size > max_bytes:
            raise WorkspaceError(
                f"replacement too large (maximum {max_bytes} bytes); apply the change "
                "with run_terminal_command instead"
            )

    if eol is None:
        check_size(len(text.encode()) + count * (len(new.encode()) - len(old.encode())))
        return text.replace(old, new), count

    # Mixed line endings make the byte cost vary by match. Bound each append
    # instead of re.sub building a list of every expanded replacement first.
    out = bytearray()
    lf = new.encode()
    crlf = new.replace("\n", "\r\n").encode()
    start, line_end = 0, -1
    for match in eol.finditer(text):
        if "\n" in old:
            use_crlf = match.end() - match.start() > len(old)  # at least one CRLF in the match
        elif match.end() > line_end:
            # Reuse the ending across hits on the same line. An unterminated last line uses CRLF.
            line_end = text.find("\n", match.end())
            use_crlf = line_end < 0 or text[line_end - 1] == "\r"
            if line_end < 0:
                line_end = len(text)
        replacement = crlf if use_crlf else lf
        gap = text[start:match.start()].encode()
        check_size(len(out) + len(gap) + len(replacement))
        out.extend(gap)
        out.extend(replacement)
        start = match.end()
    tail = text[start:].encode()
    check_size(len(out) + len(tail))
    out.extend(tail)
    return out.decode(), count


def _numbered(lines: list[str], first: int, *, max_lines: int = 40, width: int = 300) -> str:
    rows = []
    for i, line in enumerate(lines[:max_lines]):
        clip = line if len(line) <= width else line[:width] + "…"
        rows.append(f"{first + i}: {clip}")
    if len(lines) > max_lines:
        rows.append(f"… ({len(lines) - max_lines} more lines)")
    return "\n".join(rows)


# The hint runs on the event loop after a failed edit: it gets this long, and
# compares at most this much of a line.
_CLOSEST_BUDGET_S = 0.2
_CLOSEST_LINE = 400


def _alike(window: list[str], target: list[str], deadline: float) -> float:
    """How alike two blocks are (0 to 1), line against line: the anchor lined
    them up. Comparing them whole, character by character, took seconds for
    80 lines. 0 once the deadline has passed."""
    same = size = 0.0
    for a, b in itertools.zip_longest(window, target, fillvalue=""):
        a, b = a[:_CLOSEST_LINE], b[:_CLOSEST_LINE]
        weight = len(a) + len(b) + 2
        size += weight
        if a == b:
            same += weight
        elif time.monotonic() > deadline:
            return 0.0
        else:
            same += difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() * weight
    return same / size if size else 0.0


def _closest_match(text: str, old: str) -> str:
    """Where the model probably meant: the window most similar to old_string,
    anchored on lines that match ignoring surrounding whitespace. Bounded."""
    olines = old.replace("\r\n", "\n").split("\n")
    k = len(olines)
    lines = text.replace("\r\n", "\n").split("\n")
    if k > 80 or len(lines) > 100_000:
        return ""
    stripped_old = [ln.strip() for ln in olines]
    anchors: dict[str, int] = {}
    for idx, s in enumerate(stripped_old):
        if s and s not in anchors:
            anchors[s] = idx
    if not anchors:
        return ""
    starts: set[int] = set()
    for i, line in enumerate(lines):
        idx = anchors.get(line.strip())
        if idx is not None:
            starts.add(max(0, i - idx))
            if len(starts) >= 300:
                break
    if not starts:
        return ""
    best, best_start = 0.0, -1
    deadline = time.monotonic() + _CLOSEST_BUDGET_S
    for start in sorted(starts):
        ratio = _alike(lines[start:start + k], olines, deadline)
        if ratio > best:
            best, best_start = ratio, start
        if time.monotonic() > deadline:
            break
    if best_start < 0 or best < 0.5:
        return ""
    candidate = lines[best_start:best_start + k]
    return (
        f"\nClosest text in the file (lines {best_start + 1}-{best_start + len(candidate)}, {int(best * 100)}% similar); "
        "compare indentation, whitespace and punctuation:\n"
        + _numbered(candidate, best_start + 1, max_lines=30)
    )


def _edit_snippet(text: str, updated: str, old: str, new: str) -> str:
    """The edited region with line numbers, so the model can verify the result
    without re-reading the file."""
    at = _find_old(text, old, new)
    if at < 0:
        return ""
    first = text.count("\n", 0, at) + 1
    lines = updated.replace("\r\n", "\n").split("\n")
    span = new.replace("\r\n", "\n").count("\n") + 1
    lo = max(1, first - 3)
    hi = min(len(lines), first + span - 1 + 3)
    return _numbered(lines[lo - 1:hi], lo)


def _edit_first_line(text: str, old: str, new: str) -> int | None:
    """1-based file line of old_string, or None when it cannot be located."""
    at = _find_old(text, old, new)
    return None if at < 0 else text.count("\n", 0, at) + 1


def _post_edit_snippet(text: str, new: str) -> tuple[str, int | None]:
    """Numbered edited region from post-edit file text (the connector path
    never sees the pre-edit bytes). Returns (snippet, first line of the edit)."""
    from ..workspace import _READ_MAX_LINES

    if not new:
        return "", None  # a deletion leaves no anchor in the edited file
    if text.count("\n") >= _READ_MAX_LINES:
        return "", None  # a full first page: the edit may be past it, and this an older identical text
    used = new
    at = text.find(used)
    if at < 0 and "\r\n" in text and "\r" not in used:
        used = used.replace("\n", "\r\n")
        at = text.find(used)
    if at < 0 or text.find(used, at + 1) >= 0:
        return "", None
    first = text.count("\n", 0, at) + 1
    lines = text.replace("\r\n", "\n").split("\n")
    span = used.replace("\r\n", "\n").count("\n") + 1
    lo = max(1, first - 3)
    hi = min(len(lines), first + span - 1 + 3)
    return _numbered(lines[lo - 1:hi], lo), first


_EDITS_MAX = 100


def _parse_edits(args: dict) -> tuple[list[tuple[str, str, bool]], list[int]]:
    """One edit (old_string/new_string/replace_all) or an ordered edits list,
    and the numbers (from 1) of the list's edits skipped as no-ops: an edit
    whose old_string and new_string are identical changes nothing, so it is
    left out instead of failing the edits around it."""
    raw = args.get("edits")
    single = args.get("old_string") not in (None, "")
    # Schema-filling models send every property: an empty edits list next to
    # a real old_string, or empty old_string/new_string next to real edits.
    if raw in ([], "") and single:
        raw = None
    if raw is not None:
        if single:
            first = raw[0] if isinstance(raw, list) and raw and isinstance(raw[0], dict) else {}
            same = (
                isinstance(raw, list)
                and len(raw) == 1
                and first.get("old_string") == args.get("old_string")
                and first.get("new_string") == args.get("new_string")
            )
            if not same:
                raise WorkspaceError("pass either edits or old_string/new_string, not both")
        if not isinstance(raw, list) or not 1 <= len(raw) <= _EDITS_MAX:
            raise WorkspaceError(f"edits must be a list of 1 to {_EDITS_MAX} objects")
        items = raw
    else:
        _require(args, "old_string", "new_string")
        items = [args]
    edits: list[tuple[str, str, bool]] = []
    skipped: list[int] = []
    total = 0
    for index, item in enumerate(items, 1):
        where = f"edits[{index - 1}]: " if raw is not None else ""
        if not isinstance(item, dict):
            raise WorkspaceError(f"{where}each edit must be an object")
        old, new = item.get("old_string"), item.get("new_string")
        if not isinstance(old, str) or not isinstance(new, str):
            raise WorkspaceError(f"{where}old_string and new_string must be strings")
        if not old:
            raise WorkspaceError(f"{where}old_string is empty. Set it to the exact text to replace; use write_file to create a file")
        if old == new:
            if len(items) == 1:
                raise WorkspaceError(f"{where}old_string and new_string are identical; nothing to change")
            skipped.append(index)
            continue
        if "\x00" in old or "\x00" in new:
            raise WorkspaceError(f"{where}replacement strings must not contain NUL bytes")
        size = len(old.encode("utf-8")) + len(new.encode("utf-8"))
        if len(old.encode("utf-8")) > 200_000 or len(new.encode("utf-8")) > 200_000:
            raise WorkspaceError(f"{where}old_string or new_string exceeds 200000 UTF-8 bytes; edit a smaller span")
        total += size
        edits.append((old, new, _as_bool(item.get("replace_all"), strict=where + "replace_all")))
    if total > 800_000:
        raise WorkspaceError("edits exceed 800000 UTF-8 bytes in total; split them across calls")
    if not edits:
        raise WorkspaceError("every edit's old_string and new_string are identical; nothing to change")
    return edits, skipped


def _multi_diff(path: str, before: str, after: str, limit: int = 4000) -> str:
    """Unified diff of the whole change set with real line numbers."""
    if max(before.count("\n"), after.count("\n")) >= 4000:
        return ""
    a_side, b_side = _diff_sides(path)
    diff = difflib.unified_diff(
        before.replace("\r\n", "\n").split("\n"),
        after.replace("\r\n", "\n").split("\n"),
        fromfile=a_side, tofile=b_side, lineterm="", n=2,
    )
    body = "\n".join(list(diff)[2:])
    return body if len(body) <= limit else body[:limit] + "\n… (diff clipped)"
