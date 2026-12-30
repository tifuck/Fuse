"""File tools (read_file, write_file, search_replace) through workspace.execute.

The SSH host is a fake (tests.core.tools._support): Fuse's real SFTP logic
(paging, atomic publish, in-place edits) runs against an in-memory file
system; nothing on this machine is read or written. The last tests drive
the connector path through FakeConnector on the same kind of file system.
"""
import asyncio
import json
import posixpath

import pytest

from app import db, hosts, workspace
from tests.core.tools._support import make_host, make_project


def call(h, name, **args):
    """One tool call on the bound host; returns (body without the host label, rec)."""
    text, rec = asyncio.run(workspace.execute(
        name, json.dumps(args), user_id=h.uid, bound_host_id=h.host_id, bound_cwd=h.root))
    return workspace.unlabel_host(h.alias, text), rec


def put(h, rel, data):
    return h.fs.write(posixpath.join(h.root, rel), data)


# -- grep --------------------------------------------------------------------

@pytest.mark.parametrize("literal", [True, False])
def test_grep_finds_a_protected_value_with_regex_characters(ssh_host, literal):
    from app import secret_guard

    real = "pa$$w0rd+x9.Kq2*Lm8?"
    secret_guard.add_manual(ssh_host.uid, "ODD_PASSWORD", real)
    [item] = secret_guard.map_for(ssh_host.uid).items
    ssh_host.shell.on(lambda command: "FUSE_DL" in command, out=f"./conf.ini:1:{real}\n")

    body, rec = call(ssh_host, "grep", pattern=item.fake, literal=literal)

    assert rec["status"] == "done" and "conf.ini:1:" in body
    [command] = ssh_host.shell.asked
    assert r"-- 'pa\$\$w0rd\+x9\.Kq2\*Lm8\?' " in command  # each character escaped once


def test_a_literal_grep_for_a_protected_value_of_several_lines_is_refused(ssh_host):
    from app import secret_guard

    real = "first+Qx7Lm2Vn9\nsecond.Zk3Jh6Fd1"
    secret_guard.add_manual(ssh_host.uid, "TWO_LINES", real)
    [item] = secret_guard.map_for(ssh_host.uid).items

    body, rec = call(ssh_host, "grep", pattern=item.fake, literal=True)

    assert rec["status"] == "error" and "literal search needs one line" in body
    assert not any(part in body + json.dumps(rec) for part in real.split("\n"))
    assert ssh_host.shell.asked == []


SECRET_HITS = ".env-1-A=1\n.env:2:hit\n--\n.env:9:hit\n"


@pytest.mark.parametrize("out,kept,hidden", [
    # Only withheld matches before the cap: nothing of the next file is left.
    (SECRET_HITS + "--\nb.py-1-x\nb.py:2:hit\n", [], 2),
    (SECRET_HITS + "b.py-1-x\nb.py:2:hit\n", [], 2),
    # A visible match keeps its own context, before and after withheld ones.
    ("a.py-1-x\na.py:2:hit\na.py-3-y\n--\n.env:2:hit\n--\nb.py-1-x\nb.py:2:hit\n",
     ["a.py-1-x", "a.py:2:hit", "a.py-3-y"], 1),
    (".env:2:hit\n--\na.py-1-x\na.py:2:hit\na.py-3-y\n--\nb.py-1-x\nb.py:2:hit\n",
     ["a.py-1-x", "a.py:2:hit", "a.py-3-y"], 1),
    # No '--' between files (grep's batches, the Windows connector).
    (".env:2:hit\na.py:2:hit\na.py-3-y\nb.py-1-x\nb.py:2:hit\n", ["a.py:2:hit", "a.py-3-y"], 1),
    ("a.py:2:hit\na.py-3-y\n.env:2:hit\na.py-9-z\na.py:10:hit\n", ["a.py:2:hit", "a.py-3-y"], 1),
    # Context that runs on to the next match of the same file stays, and a
    # form feed does not end its line.
    (".env:2:hit\na.py:2:hit\na.py-3-y\na.py:4:hit\n", ["a.py:2:hit", "a.py-3-y"], 1),
    (".env:2:hit\na.py:2:hit\na.py-3-y\f2024-12-05\na.py-4-w\n--\nb.py-1-x\nb.py:2:hit\n",
     ["a.py:2:hit", "a.py-3-y\f2024-12-05", "a.py-4-w"], 1),
])
def test_a_capped_grep_leaves_no_context_without_its_match(out, kept, hidden):
    from app.workspace_ops.search_render import _format_search_lines

    assert _format_search_lines(out, root="", windows=False, grep=True, hide_secrets=True,
                                cap_lines=2, probed=True) == (kept, hidden, True)


@pytest.mark.parametrize("sep", ["\r", "\v", "\f", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029"])
def test_a_secret_line_is_withheld_whole_whatever_character_is_in_it(ssh_host, sep):
    from app.workspace_ops.search_render import _filter_grep_include, _render_grep_output

    out = f"./.env:1:A=1{sep}TOKEN=leaked\n./app.py:1:x{sep}y\r\n"
    ssh_host.shell.on(lambda command: "FUSE_DL" in command, out=out)

    body, rec = call(ssh_host, "grep", pattern="x", no_ignore=True)

    assert "leaked" not in body + json.dumps(rec) and "(1 result(s) in secret-named files" in body
    assert body.startswith(f"app.py:1:x{sep}y\n")
    # An older connector's JSON events and an include filter keep the line whole too.
    event = {"type": "match", "data": {"path": {"text": ".env"}, "line_number": 1,
                                       "lines": {"text": f"A=1{sep}TOKEN=leaked\n"}}}
    assert _render_grep_output(json.dumps(event, ensure_ascii=False) + "\n") == f".env:1:A=1{sep}TOKEN=leaked"
    assert _filter_grep_include(out, "app.py") == f"./app.py:1:x{sep}y\r"


def test_a_grep_of_exactly_the_line_limit_is_not_called_partial():
    from app.workspace_ops.search_render import _GREP_MAX_LINES, _format_search_lines

    def more(out):
        return _format_search_lines(out, root="", windows=False, grep=True, hide_secrets=True,
                                    cap_lines=_GREP_MAX_LINES + 5, probed=True)[2]

    full = "".join(f"a.py:{i}:x\n" for i in range(1, _GREP_MAX_LINES + 1))
    assert not more("") and not more(full) and not more(full[:-1])
    assert more(full + "b.py:1:x\n") and more(full + "b.py:1:x")


# -- read_file ---------------------------------------------------------------

def test_read_numbers_lines_and_says_where_the_file_ends(ssh_host):
    put(ssh_host, "a.txt", "alpha\nbeta\r\ngamma\n")
    body, rec = call(ssh_host, "read_file", path="a.txt")

    assert rec["status"] == "done"
    assert rec["path"] == posixpath.join(ssh_host.root, "a.txt")
    # The CR of a CRLF line is not shown (the model could not reproduce it).
    assert body == "1: alpha\n2: beta\n3: gamma\n\n(End of file — 3 lines.)"


def test_read_window_continues_exactly_where_it_stopped(ssh_host):
    put(ssh_host, "n.txt", "".join(f"line{i}\n" for i in range(1, 11)))

    body, _ = call(ssh_host, "read_file", path="n.txt", offset=4, limit=3)
    assert body.splitlines()[:3] == ["4: line4", "5: line5", "6: line6"]
    assert "(Showing lines 4-6" in body and body.endswith("Use offset=7 to continue.)")

    last, _ = call(ssh_host, "read_file", path="n.txt", offset=10, limit=3)
    assert last == "10: line10\n\n(End of file — 10 lines.)"

    beyond, rec = call(ssh_host, "read_file", path="n.txt", offset=11)
    assert rec["status"] == "error" and "beyond the end of the file" in beyond


def test_read_caps_a_page_by_lines_and_by_bytes(ssh_host):
    put(ssh_host, "long.txt", "".join(f"{i}\n" for i in range(1, 2501)))
    body, _ = call(ssh_host, "read_file", path="long.txt")
    assert body.splitlines()[1999] == "2000: 2000"
    assert "2001: 2001" not in body
    assert "Use offset=2001 to continue." in body

    put(ssh_host, "wide.txt", "".join(("x" * 200) + "\n" for _ in range(1000)))
    body, _ = call(ssh_host, "read_file", path="wide.txt")
    shown = [line for line in body.splitlines() if line.startswith(tuple("0123456789")) and ": x" in line]
    assert len(body.encode()) <= 52 * 1024
    assert "Output capped at 50KB" in body
    assert f"Use offset={len(shown) + 1} to continue." in body


def test_a_page_that_fills_the_byte_window_exactly_at_eof_is_the_end(ssh_host):
    put(ssh_host, "wide.txt", ("x" * 16383 + "\n") * 4)  # exactly one 64 KiB SFTP window
    body, _ = call(ssh_host, "read_file", path="wide.txt")
    assert body.endswith("(End of file — 4 lines.)")


def test_raw_reads_keep_crlf_line_endings(ssh_host):
    put(ssh_host, "win.txt", "one\r\ntwo\r\nthree")
    for args, want in (({}, "one\r\ntwo\r\nthree"), ({"offset": 2, "limit": 1}, "two\r\n")):
        text, _ = asyncio.run(workspace.execute(
            "read_file", json.dumps({"path": "win.txt", **args}), user_id=ssh_host.uid,
            bound_host_id=ssh_host.host_id, bound_cwd=ssh_host.root, raw=True))
        assert workspace.unlabel_host(ssh_host.alias, text) == want


def test_read_refuses_directories_missing_files_and_binary_data(ssh_host):
    ssh_host.fs.makedirs(posixpath.join(ssh_host.root, "sub"))
    put(ssh_host, "blob.bin", b"\x7fELF\x00\x01\x02")

    text, rec = call(ssh_host, "read_file", path="sub")
    assert rec["status"] == "error" and "use list_dir" in text
    text, rec = call(ssh_host, "read_file", path="nope.txt")
    assert rec["status"] == "error" and "no such file" in text
    text, rec = call(ssh_host, "read_file", path="blob.bin")
    assert rec["status"] == "error" and "binary" in text


def test_read_image_returns_a_decoded_frame_not_bytes(ssh_host):
    # One real decode (a child interpreter with PIL): ~0.3 s.
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (40, 20), "red").save(out, format="PNG")
    put(ssh_host, "shot.png", out.getvalue())

    body, rec = call(ssh_host, "read_file", path="shot.png")

    assert rec["status"] == "done"
    assert rec["image"]["mime"] == "image/png"
    assert (rec["image"]["width"], rec["image"]["height"]) == (40, 20)
    assert body.startswith("Image: PNG, 40×20")
    text, rec = call(ssh_host, "read_file", path="shot.png", offset=2)
    assert rec["status"] == "error" and "only to text files" in text


# -- write_file --------------------------------------------------------------

def test_write_creates_then_overwrites_and_reports_the_clobber(ssh_host):
    body, rec = call(ssh_host, "write_file", path="new/deep/f.txt", content="héllo\n")
    path = posixpath.join(ssh_host.root, "new/deep/f.txt")
    assert rec["status"] == "done"
    assert body == f"created {path} (7 bytes)"
    assert ssh_host.fs.read(path) == "héllo\n".encode()

    body, rec = call(ssh_host, "write_file", path="new/deep/f.txt", content="x")
    assert body == f"overwrote {path} (1 bytes; was 7 bytes)"
    assert ssh_host.fs.read(path) == b"x"
    # Atomic publish leaves no sibling temp file behind.
    assert ssh_host.fs.listdir(posixpath.dirname(path)) == ["f.txt"]


def test_overwrite_keeps_the_existing_file_mode(ssh_host):
    path = put(ssh_host, "run.sh", "#!/bin/sh\n")
    ssh_host.fs.chmod(path, 0o750)

    _, rec = call(ssh_host, "write_file", path="run.sh", content="#!/bin/sh\necho hi\n")

    assert rec["status"] == "done"
    assert ssh_host.fs.mode(path) == 0o750
    _, rec = call(ssh_host, "write_file", path="new.sh", content="x")
    assert ssh_host.fs.mode(posixpath.join(ssh_host.root, "new.sh")) == 0o666  # new: 0666 less the host umask


def test_write_refuses_directories_nul_bytes_and_oversized_content(ssh_host):
    ssh_host.fs.makedirs(posixpath.join(ssh_host.root, "d"))
    text, rec = call(ssh_host, "write_file", path="d", content="x")
    assert rec["status"] == "error"
    assert ssh_host.fs.isdir(posixpath.join(ssh_host.root, "d"))
    assert ssh_host.fs.listdir(posixpath.join(ssh_host.root, "d")) == []

    text, rec = call(ssh_host, "write_file", path="z.txt", content="a\x00b")
    assert rec["status"] == "error" and "NUL" in text
    text, rec = call(ssh_host, "write_file", path="z.txt", content="x" * 400_001)
    assert rec["status"] == "error" and "400000" in text
    assert not ssh_host.fs.exists(posixpath.join(ssh_host.root, "z.txt"))


# -- search_replace ----------------------------------------------------------

def test_replace_edits_one_exact_match_and_shows_numbered_lines(ssh_host):
    path = put(ssh_host, "m.py", "a = 1\nb = 2\nc = 3\n")

    body, rec = call(ssh_host, "search_replace", path="m.py", old_string="b = 2", new_string="b = 20")

    assert rec["status"] == "done"
    assert ssh_host.fs.read(path) == b"a = 1\nb = 20\nc = 3\n"
    assert body.startswith(f"updated {path} (1 replacement):")
    assert "2: b = 20" in body


def test_an_ambiguous_match_is_refused_and_replace_all_takes_every_one(ssh_host):
    path = put(ssh_host, "dup.txt", "x\ny\nx\n")

    text, rec = call(ssh_host, "search_replace", path="dup.txt", old_string="x", new_string="z")
    assert rec["status"] == "error"
    assert "not unique (2 occurrences, at lines 1, 3)" in text
    assert ssh_host.fs.read(path) == b"x\ny\nx\n"

    body, rec = call(ssh_host, "search_replace", path="dup.txt", old_string="x", new_string="z", replace_all=True)
    assert rec["status"] == "done" and "(2 replacements)" in body
    assert ssh_host.fs.read(path) == b"z\ny\nz\n"


def test_a_missing_match_changes_nothing_and_points_at_the_closest_text(ssh_host):
    path = put(ssh_host, "f.py", "def f():\n    return 1\n")

    text, rec = call(ssh_host, "search_replace", path="f.py", old_string="def f():\n  return 1", new_string="x")

    assert rec["status"] == "error"
    assert text.startswith("old_string not found")
    assert "Closest text in the file (lines 1-2" in text
    assert ssh_host.fs.read(path) == b"def f():\n    return 1\n"


def test_crlf_file_accepts_lf_edits_and_keeps_its_line_endings(ssh_host):
    path = put(ssh_host, "win.txt", "one\r\ntwo\r\nthree\r\n")

    _, rec = call(ssh_host, "search_replace", path="win.txt", old_string="one\ntwo", new_string="1\n2\n2b")

    assert rec["status"] == "done"
    assert ssh_host.fs.read(path) == b"1\r\n2\r\n2b\r\nthree\r\n"


def test_several_edits_apply_in_order_or_not_at_all(ssh_host):
    path = put(ssh_host, "e.txt", "alpha beta gamma\n")

    _, rec = call(ssh_host, "search_replace", path="e.txt", edits=[
        {"old_string": "alpha", "new_string": "ALPHA"},
        {"old_string": "ALPHA beta", "new_string": "AB"},
    ])
    assert rec["status"] == "done"
    assert ssh_host.fs.read(path) == b"AB gamma\n"

    text, rec = call(ssh_host, "search_replace", path="e.txt", edits=[
        {"old_string": "gamma", "new_string": "G"},
        {"old_string": "missing", "new_string": "M"},
    ])
    assert rec["status"] == "error"
    assert text.startswith("edit 2 of 2: old_string not found") and "No edits were applied." in text
    assert ssh_host.fs.read(path) == b"AB gamma\n"


def test_replace_refuses_missing_files_and_no_op_edits(ssh_host):
    text, rec = call(ssh_host, "search_replace", path="ghost.txt", old_string="a", new_string="b")
    assert rec["status"] == "error" and "write_file" in text
    assert not ssh_host.fs.exists(posixpath.join(ssh_host.root, "ghost.txt"))

    put(ssh_host, "same.txt", "a\n")
    text, rec = call(ssh_host, "search_replace", path="same.txt", old_string="a", new_string="a")
    assert rec["status"] == "error" and "identical" in text


def test_a_no_op_edit_in_a_list_is_skipped(ssh_host):
    h = ssh_host
    path = put(h, "n.txt", "a\nb\nc\n")

    body, rec = call(h, "search_replace", path="n.txt", edits=[
        {"old_string": "a", "new_string": "A"},
        {"old_string": "b", "new_string": "b"},
        {"old_string": "c", "new_string": "C"},
    ])
    assert rec["status"] == "done"
    assert h.fs.read(path) == b"A\nb\nC\n"
    assert "(Skipped edit 2 of 3: its old_string and new_string are identical.)" in body


@pytest.mark.parametrize("machine", ["ssh_host", "agent_host"])
def test_a_miss_after_a_skipped_edit_keeps_the_models_numbers(machine, request):
    h = request.getfixturevalue(machine)
    path = put(h, "n.txt", "A\nb\nC\n")

    text, rec = call(h, "search_replace", path="n.txt", edits=[
        {"old_string": "b", "new_string": "b"},
        {"old_string": "zzz", "new_string": "Z"},
    ])
    assert rec["status"] == "error"
    assert "edit 2 of 2: old_string not found" in text
    assert "No text close to old_string is in the file" in text
    assert h.fs.read(path) == b"A\nb\nC\n"


def test_concurrent_edits_of_one_file_are_serialized_and_none_is_lost(ssh_host):
    path = put(ssh_host, "c.txt", "".join(f"k{i} = 0\n" for i in range(6)))

    async def edits():
        return await asyncio.gather(*(
            workspace.execute("search_replace", json.dumps({"path": "c.txt", "old_string": f"k{i} = 0",
                                                            "new_string": f"k{i} = 1"}),
                              user_id=ssh_host.uid, bound_host_id=ssh_host.host_id, bound_cwd=ssh_host.root)
            for i in range(6)
        ))

    results = asyncio.run(edits())

    assert [rec["status"] for _, rec in results] == ["done"] * 6
    assert ssh_host.fs.read(path) == "".join(f"k{i} = 1\n" for i in range(6)).encode()


# -- confinement and modes ---------------------------------------------------

def test_paths_outside_the_working_root_are_refused_without_a_gate(ssh_host):
    outside = ssh_host.fs.write("/srv/secret.txt", "top secret\n")

    for path in ("../secret.txt", outside, "sub/../../secret.txt"):
        text, rec = call(ssh_host, "read_file", path=path)
        assert rec["status"] == "error" and "outside the project root" in text, path
        assert "top secret" not in text
    text, rec = call(ssh_host, "write_file", path="../planted.txt", content="x")
    assert rec["status"] == "error"
    assert not ssh_host.fs.exists("/srv/planted.txt")
    text, rec = call(ssh_host, "read_file", path="a\nb")
    assert rec["status"] == "error" and "control characters" in text


def test_a_sibling_folder_sharing_the_root_prefix_is_outside(ssh_host):
    sibling = ssh_host.root + "-other"
    ssh_host.fs.write(f"{sibling}/s.txt", "sibling secret\n")

    for path in (f"{sibling}/s.txt", f"../{posixpath.basename(ssh_host.root)}-other/s.txt"):
        text, rec = call(ssh_host, "read_file", path=path)
        assert rec["status"] == "error" and "outside the project root" in text, path
        assert "sibling secret" not in text
    _, rec = call(ssh_host, "write_file", path=f"{sibling}/planted.txt", content="x")
    assert rec["status"] == "error" and not ssh_host.fs.exists(f"{sibling}/planted.txt")


def test_a_named_other_host_uses_its_own_working_root(ssh_host):
    other_root = "/srv/other"
    make_host(ssh_host.uid, "box2", default_cwd=other_root)
    put(ssh_host, "f.txt", "project copy\n")
    ssh_host.fs.write(f"{other_root}/f.txt", "other host copy\n")

    body, rec = call(ssh_host, "read_file", path="f.txt", host="box2")

    assert rec["status"] == "done" and "1: other host copy" in body
    text, rec = call(ssh_host, "read_file", path=posixpath.join(ssh_host.root, "f.txt"), host="box2")
    assert rec["status"] == "error" and "project copy" not in text  # the project root is the bound host's only


def test_a_disabled_host_runs_nothing(ssh_host):
    put(ssh_host, "f.txt", "data\n")
    db.execute("UPDATE user_hosts SET disabled=1 WHERE id=?", (ssh_host.host_id,))

    text, rec = call(ssh_host, "read_file", path="f.txt")
    assert rec["status"] == "error" and "host is disabled" in text
    text, rec = call(ssh_host, "read_file", path="f.txt", host="box")
    assert rec["status"] == "error" and "unknown host alias" in text
    _, rec = call(ssh_host, "run_terminal_command", command="touch marker")
    assert rec["status"] == "error"
    assert ssh_host.shell.raw == []  # the host was never asked to run anything


def test_read_only_mode_blocks_every_mutating_tool(ssh_host):
    path = put(ssh_host, "keep.txt", "v1\n")
    hosts.set_settings(ssh_host.uid, permission_mode="read_only")

    for name, args in (("write_file", {"path": "keep.txt", "content": "v2"}),
                       ("search_replace", {"path": "keep.txt", "old_string": "v1", "new_string": "v2"}),
                       ("run_terminal_command", {"command": "echo v2 > keep.txt"})):
        text, rec = call(ssh_host, name, **args)
        assert rec["status"] == "error" and rec["kind"] == "not_allowed", name
    assert ssh_host.fs.read(path) == b"v1\n"
    _, rec = call(ssh_host, "read_file", path="keep.txt")
    assert rec["status"] == "done"


def test_a_read_only_project_blocks_writes_inside_it(ssh_host):
    path = put(ssh_host, "src/x.txt", "v1\n")
    make_project(ssh_host.uid, ssh_host.host_id, ssh_host.root, permission_mode="read_only")

    text, rec = call(ssh_host, "write_file", path="src/x.txt", content="v2")

    assert rec["status"] == "error" and "read-only" in text
    assert ssh_host.fs.read(path) == b"v1\n"


def test_a_home_path_is_outside_a_project_root(ssh_host):
    ssh_host.fs.write(f"{ssh_host.home}/notes.txt", "home words\n")

    text, rec = call(ssh_host, "read_file", path="~/notes.txt")

    assert rec["status"] == "error" and "outside the project root" in text and "home words" not in text


def test_unknown_or_reserved_host_aliases_are_refused(ssh_host):
    for alias, why in (("nowhere", "unknown host alias"), ("localhost", "not allowed")):
        text, rec = call(ssh_host, "read_file", path="x", host=alias)
        assert rec["status"] == "error" and why in text


# -- connector path ----------------------------------------------------------

def test_connector_read_of_an_exact_page_is_not_reported_as_continuing(agent_host):
    put(agent_host, "three.txt", "a\nb\nc\n")
    body, _ = call(agent_host, "read_file", path="three.txt", limit=3)
    assert body.endswith("(End of file — 3 lines.)")

    put(agent_host, "four.txt", "a\nb\nc\nd\n")
    body, _ = call(agent_host, "read_file", path="four.txt", limit=3)
    assert body.endswith("Use offset=4 to continue.)")
    assert "4: d" not in body
    # One look one line ahead answers both, not a second request per read.
    assert [op for op, _ in agent_host.connector.calls].count("read") == 2


def raw_read(h, **args):
    text, rec = asyncio.run(workspace.execute(
        "read_file", json.dumps(args), user_id=h.uid, bound_host_id=h.host_id, bound_cwd=h.root, raw=True))
    return workspace.unlabel_host(h.alias, text), rec


def test_connector_reads_text_its_line_read_refuses_through_the_bytes(agent_host):
    # Telemetry 2026-11-30..12-12: 151 not_text (109 of them .log files) and 74 too_large "64KB read frame"
    # failures, mostly run_code's raw reads, which skipped the byte fallback a direct read had.
    put(agent_host, "app.log", b"start\n\xff\xfe bad byte\nend\n")
    put(agent_host, "out.txt", "\ufeffhello\r\nworld\r\n".encode("utf-16-le"))
    put(agent_host, "one.json", "[" + "1," * 40_000 + "1]\nnext\n")
    put(agent_host, "blob.bin", b"\x7fELF\x00\x01\x02")

    body, rec = call(agent_host, "read_file", path="app.log")
    assert body.splitlines()[1] == "2: \ufffd\ufffd bad byte" and rec["read_fallback"] is True
    text, rec = raw_read(agent_host, path="app.log")
    assert text == "start\n\ufffd\ufffd bad byte\nend\n" and rec["read_fallback"] is True
    assert raw_read(agent_host, path="out.txt")[0] == "hello\r\nworld\r\n"
    assert raw_read(agent_host, path="app.log", offset=3, limit=1)[0] == "end\n"

    body, _ = call(agent_host, "read_file", path="one.json")
    assert "(line truncated to 2000 chars)" in body and "2: next" in body
    text, _ = raw_read(agent_host, path="one.json")
    assert text == "[" + "1," * 40_000 + "1]\nnext\n"

    text, rec = raw_read(agent_host, path="blob.bin")
    assert rec["status"] == "error" and "binary" in text
    text, rec = call(agent_host, "read_file", path="blob.bin")
    assert rec["status"] == "error" and "binary" in text


def test_an_ssh_raw_read_of_a_line_past_the_read_window_comes_whole(ssh_host):
    put(ssh_host, "one.json", "[" + "1," * 40_000 + "1]\nnext\n")
    text, rec = raw_read(ssh_host, path="one.json")
    assert text == "[" + "1," * 40_000 + "1]\nnext\n" and rec["read_fallback"] is True
    body, _ = call(ssh_host, "read_file", path="one.json")
    assert "(line truncated to 2000 chars)" in body and "2: next" in body


def test_connector_write_creates_a_missing_parent_first(agent_host):
    body, rec = call(agent_host, "write_file", path="made/here/f.txt", content="ok\n")

    path = posixpath.join(agent_host.root, "made/here/f.txt")
    assert rec["status"] == "done" and body == f"created {path} (3 bytes)"
    assert agent_host.fs.read(path) == b"ok\n"


def test_connector_crlf_edit_is_retried_with_crlf_and_never_as_a_write(agent_host):
    path = put(agent_host, "w.txt", "one\r\ntwo\r\n")

    _, rec = call(agent_host, "search_replace", path="w.txt", old_string="one\ntwo", new_string="1\n2")
    assert rec["status"] == "done"
    assert agent_host.fs.read(path) == b"1\r\n2\r\n"

    text, rec = call(agent_host, "search_replace", path="w.txt", old_string="\r\n", new_string="\n")
    assert rec["status"] == "error" and "not unique" in text
    assert "write" not in [op for op, _ in agent_host.connector.calls]
    assert agent_host.fs.read(path) == b"1\r\n2\r\n"


def test_browse_has_no_up_from_a_windows_drive_or_share_root(agent_host):
    for path in ("C:\\", "\\\\srv\\share\\"):
        agent_host.connector.overrides["browse"] = {
            "ok": True, "out": json.dumps({"path": path, "parent": "", "home": "", "entries": []})}
        view = asyncio.run(workspace.browse(agent_host.uid, agent_host.host_id, path))
        assert view["path"] == path and view["parent"] == ""


def test_the_fake_host_itself_refuses_unconfined_paths(ssh_host):
    """Defense in depth: whatever app code decides, the fake file system only
    takes clean absolute paths (and has no route to the real machine)."""
    for path in ("relative.txt", "~/x", "/srv/app/../etc/passwd", "//etc/passwd"):
        with pytest.raises(AssertionError, match="FakeFS refuses"):
            ssh_host.fs.check(path)


@pytest.mark.parametrize("machine", ["ssh_host", "agent_host"])
def test_text_that_starts_like_an_image_is_read_as_text(machine, request):
    h = request.getfixturevalue(machine)
    put(h, "cars.md", "BMW 3 series\n")
    put(h, "formats.txt", "GIF89a is a format\n")

    body, rec = call(h, "read_file", path="cars.md")
    assert rec["status"] == "done" and body.startswith("1: BMW 3 series"), body
    body, rec = call(h, "read_file", path="formats.txt", offset=1)
    assert rec["status"] == "done" and body.startswith("1: GIF89a is a format"), body


def test_a_chatty_login_profile_does_not_become_the_browsed_folder(ssh_host):
    from app.workspace_ops import transport

    ssh_host.fs.makedirs(posixpath.join(ssh_host.root, "src"))
    ssh_host.shell.on("pwd && ls -1p", out=f"Welcome to box\n{transport._SSH_BEGIN}\n{ssh_host.root}\nsrc/\nREADME.md\n")

    view = asyncio.run(workspace.browse(ssh_host.uid, ssh_host.host_id, ssh_host.root))

    assert view["path"] == ssh_host.root
    assert [(e["name"], e["kind"]) for e in view["entries"]] == [("src", "dir"), ("README.md", "file")]


def test_a_connector_edit_shows_its_lines_only_when_their_place_is_proven(agent_host):
    put(agent_host, "short.txt", "a\nold\nb\n")
    body, _ = call(agent_host, "search_replace", path="short.txt", old_string="old", new_string="new")
    assert "2: new" in body

    # Only the first page is read back: line 2 already said "new", the edit was at line 2502.
    path = put(agent_host, "long.txt", "a\nnew\n" + "x\n" * 2499 + "old\n")
    body, rec = call(agent_host, "search_replace", path="long.txt", old_string="old", new_string="new")
    assert rec["status"] == "done" and agent_host.fs.read(path).endswith(b"x\nnew\n")
    assert "2: new" not in body and "@@" not in body and "+new" in body

    # Even a long replacement cannot prove its location from just the first page.
    long = "a line of code that nobody writes twice in one file"
    put(agent_host, "big.txt", "a\nold\n" + "x\n" * 2500)
    body, _ = call(agent_host, "search_replace", path="big.txt", old_string="old", new_string=long)
    assert f"2: {long}" not in body and f"+{long}" in body


def test_a_directory_named_agents_md_does_not_hide_claude_md(ssh_host):
    workspace._agents_cache.clear()
    ssh_host.fs.makedirs(f"{ssh_host.root}/AGENTS.md")
    put(ssh_host, "CLAUDE.md", "Be kind.\n")
    assert asyncio.run(workspace.load_project_agents(ssh_host.uid, ssh_host.host_id, ssh_host.root)) == (
        "CLAUDE.md", "Be kind.")
    # Nor when the listing is cut and the names are probed one by one.
    assert asyncio.run(workspace._probe_instruction_names(ssh_host.uid, ssh_host.host_id, ssh_host.root, False)) == "CLAUDE.md"


def test_windows_project_instructions_that_link_out_of_the_project_are_not_loaded(fresh_db, monkeypatch):
    import ntpath

    from tests.core.helpers import quick_user

    uid = quick_user()
    host_id = make_host(uid, "win", auth_type="agent", agent_os="windows", agent_version="1.9.0")
    root = "C:\\Proj"
    asked, reals = [], {}

    async def listing(*a, **kw):
        return "AGENTS.md\n", {"status": "done"}

    async def realpaths(user_id, hid, paths):
        asked.append(paths)
        return [reals.get(p) for p in paths]

    async def read(*a, **kw):
        return "From host win:\nBe kind.", {"status": "done", "next_offset": None}

    monkeypatch.setattr(workspace, "_list", listing)
    monkeypatch.setattr(workspace, "_realpaths", realpaths)
    monkeypatch.setattr(workspace, "_read", read)

    def load():
        workspace._agents_cache.clear()
        report = {}
        return asyncio.run(workspace.load_project_agents(uid, host_id, root, report)), report["reason"]

    reals.update({ntpath.join(root, "AGENTS.md"): "C:\\Users\\me\\.ssh\\id_ed25519", root: "c:\\proj"})
    assert load() == (("", ""), "missing")
    assert asked[-1] == ["C:\\Proj\\AGENTS.md", root]
    reals[ntpath.join(root, "AGENTS.md")] = "C:\\PROJ\\AGENTS.md"  # inside, whatever the case
    assert load() == (("AGENTS.md", "Be kind."), "loaded")
    reals[ntpath.join(root, "AGENTS.md")] = None  # unresolved: fail closed
    assert load()[1] == "host"


def test_replace_lines_sha256_guard_rejects_concurrent_changes_and_empty_file_race(ssh_host):
    import hashlib

    path = put(ssh_host, "a.txt", "one\nold\n")
    sha_old = hashlib.sha256(b"one\nold\n").hexdigest()
    # Concurrent prepend outside the edited line is caught by _expected_sha256.
    put(ssh_host, "a.txt", "extra\none\nold\n")
    text, rec = call(ssh_host, "search_replace", path="a.txt", old_string="one\nold\n",
                     new_string="one\nnew\n", _expected_sha256=sha_old)
    assert rec["status"] == "error" and "changed" in text
    assert ssh_host.fs.read(path) == b"extra\none\nold\n"

    # Empty-file write_file with _expected_sha256 refuses to overwrite concurrent content.
    sha_empty = hashlib.sha256(b"").hexdigest()
    empty_path = put(ssh_host, "empty.txt", "concurrent\n")
    text, rec = call(ssh_host, "write_file", path="empty.txt", content="new\n", _expected_sha256=sha_empty)
    assert rec["status"] == "error" and "changed" in text
    assert ssh_host.fs.read(empty_path) == b"concurrent\n"

