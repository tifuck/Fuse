"""Workspace regressions on recording hosts; search commands are never run."""
import re

import pytest

from app import file_images
from app.workspace_ops import instructions, search_cmds, transport
from tests.core.helpers import run_async
from tests.core.tools import _support
from tests.core.tools.test_copy_file import ROOT, copy, lab, parts  # noqa: F401
from tests.core.tools.test_file_tools import call, put, raw_read
from tests.core.tools.test_shell import tool


@pytest.mark.parametrize("flag", ["off", " F ", "n", "typo"])
def test_replace_all_does_not_accept_arbitrary_truthy_strings(ssh_host, flag):
    path = put(ssh_host, "file", "aa")
    text, rec = call(ssh_host, "search_replace", path="file", old_string="a", new_string="b", replace_all=flag)
    assert rec["status"] == "error" and ssh_host.fs.read(path) == b"aa"
    assert ("replace_all must be" if flag == "typo" else "not unique") in text


@pytest.mark.parametrize("name", ["file", "new/file"])
def test_create_preserves_a_file_that_appears_during_upload(ssh_host, monkeypatch, name):
    write = _support._Handle.write

    async def racing_write(handle, data):
        await write(handle, data)
        put(ssh_host, name, "other")

    monkeypatch.setattr(_support._Handle, "write", racing_write)
    text, rec = call(ssh_host, "write_file", path=name, content="ours")
    assert rec["status"] == "error" and "changed on disk" in text
    assert ssh_host.fs.read(f"{ssh_host.root}/{name}") == b"other"
    assert not any(".fuse-tmp." in path for path in ssh_host.fs.nodes)


def test_create_uses_no_clobber_rename(ssh_host, monkeypatch):
    async def late_arrival(sftp, old, new):
        sftp.fs.write(new, "other")
        raise FileExistsError(new)

    monkeypatch.setattr(_support.FakeSFTP, "rename", late_arrival)
    text, rec = call(ssh_host, "write_file", path="file", content="ours")
    assert rec["status"] == "error" and "changed on disk" in text
    assert ssh_host.fs.read(f"{ssh_host.root}/file") == b"other"


def test_locally_clipped_connector_stderr_is_partial(agent_host):
    agent_host.shell.on("check", err="x" * 70000)
    _, rec = run_async(tool(agent_host, "run_terminal_command", command="check"))
    assert rec["output_mode"] == "partial" and not rec["output_chars_exact"]


def test_raw_image_probe_falls_back_to_unformatted_text(ssh_host):
    put(ssh_host, "fixture.png", "abc\r\ndef\r\n")
    assert raw_read(ssh_host, path="fixture.png", offset=2)[0] == "def\r\n"


def test_utf16_raw_pages_split_only_on_lf(agent_host):
    put(agent_host, "log", "a\u2028b\fc\rd\r\nsecond\nlast".encode("utf-16"))
    assert raw_read(agent_host, path="log", offset=2, limit=1)[0] == "second\n"
    assert raw_read(agent_host, path="log", limit=1)[0] == "a\u2028b\fc\rd\r\n"


def test_initial_crlf_is_one_match(ssh_host):
    path = put(ssh_host, "file", "a\r\nb")
    _, rec = call(ssh_host, "search_replace", path="file", old_string="\nb", new_string="\nc")
    assert rec["status"] == "done" and ssh_host.fs.read(path) == b"a\r\nc"


@pytest.mark.parametrize("name", ["grep", "glob"])
def test_nested_glob_uses_an_ignore_respecting_walk(ssh_host, name):
    args = {"pattern": "app/*.py"} if name == "glob" else {"pattern": "x", "include": "app/*.py"}
    for no_ignore in (False, True):
        ssh_host.shell.on(lambda cmd: "FUSE_DL" in cmd, out="")
        _, rec = call(ssh_host, name, path="app", no_ignore=no_ignore, **args)
        assert rec["status"] == "done"
    default, all_files = ssh_host.shell.asked
    assert "rg --files --hidden --null" in default and "--no-ignore" not in default
    assert r"^\./app/[^/]*\.py$" in default and "'app/*.py'" not in default
    assert "--no-ignore" in all_files and "'app/*.py'" in all_files


def test_count_filter_cannot_mask_an_upstream_error(ssh_host):
    ssh_host.shell.on(lambda cmd: "FUSE_DL" in cmd, err="invalid regex", code=2)
    _, rec = call(ssh_host, "grep", pattern="[", output_mode="count")
    assert rec["status"] == "error"
    assert "awk '!/:0$/'" in ssh_host.shell.asked[0] and "grep -av ':0$'" not in ssh_host.shell.asked[0]


def test_numeric_grep_content_is_not_a_line_number(ssh_host):
    ssh_host.shell.on(lambda cmd: "FUSE_DL" in cmd, out="./f:1:hit:" + "9" * 5000 + ":text\n")
    body, rec = call(ssh_host, "grep", pattern="hit")
    assert rec["status"] == "done" and "f:1:hit" in body


def test_explicit_timeout_flag_beats_command_diagnostic():
    data = {"error": "timed out waiting for database"}
    assert transport._agent_timed_out(data)
    for flag in (False, 0):
        assert not transport._agent_timed_out({**data, "timeout": flag})


def test_connector_receipt_does_not_claim_an_earlier_identical_line(agent_host):
    new = "already present in the first page of the file"
    path = put(agent_host, "file", new + "\n" + "x\n" * 2100 + "old")
    body, rec = call(agent_host, "search_replace", path="file", old_string="old", new_string=new)
    assert agent_host.fs.read(path).endswith(new.encode())
    assert "+" + new in body and "1: " + new not in body and "@@" not in rec["preview"]


def test_recursive_listing_preserves_spaces(agent_host):
    agent_host.connector.overrides["exec"] = {"ok": True, "out": "./ a  \r\n./b \n"}
    assert call(agent_host, "list_dir", depth=2)[0] == " a  \nb "


def test_capped_scan_is_not_the_alphabetical_start(agent_host):
    out = "".join(f"z{i}\n" for i in range(1500)) + "aaa\n"
    agent_host.connector.overrides["exec"] = {"ok": True, "out": out}
    body, rec = call(agent_host, "list_dir")
    assert rec["truncated"] and "sample" in body and "alphabetically" not in body


def test_closest_match_ends_at_actual_eof(ssh_host):
    put(ssh_host, "file", "first\nlong anchor line")
    body, _ = call(ssh_host, "search_replace", path="file", old_string="long anchor line\nx", new_string="new")
    assert "lines 2-2," in body


def test_no_digest_if_all_destinations_fail_to_open(lab):
    lab.box.fs.write(f"{ROOT}/file", b"abc")
    lab.pc.connector.overrides["write_binary"] = {"ok": False, "error": "permission denied"}
    _, rec = copy(lab, lab.box, path="file", to_host="pc")
    assert rec["status"] == "error" and rec["bytes"] == 3 and "sha256" not in rec


def test_copy_does_not_remove_another_writers_part_file(lab, monkeypatch):
    lab.pc.fs.write(f"{ROOT}/file", b"abc")
    original = _support.FakeSFTP.open

    def collide(sftp, path, mode="rb", attrs=None):
        if mode == "xb":
            sftp.fs.write(path, b"other")
        return original(sftp, path, mode, attrs)

    monkeypatch.setattr(_support.FakeSFTP, "open", collide)
    _, rec = copy(lab, lab.pc, path="file", to_host="box")
    assert rec["status"] == "error"
    [part] = parts(lab.box.fs)
    assert lab.box.fs.read(part) == b"other"


def test_globstar_in_brace_alternatives_accepts_zero_directories():
    pattern = search_cmds._include_ere("{**/a.py,**/b.py}")
    for path in ("./a.py", "./b.py", "./x/y/b.py"):
        assert re.fullmatch(pattern, path)


def test_broken_pipe_in_search_content_does_not_hide_errors(ssh_host):
    ssh_host.shell.on(lambda cmd: "FUSE_DL" in cmd, out="./a:1:broken pipe\n", err="permission denied", code=2)
    body, _ = call(ssh_host, "grep", pattern="pipe")
    assert "some files could not be searched" in body and "permission denied" in body


def test_connector_error_is_not_enriched_with_matching_stdout(agent_host):
    agent_host.connector.overrides["exec"] = {"ok": False, "exit": 2, "out": "./a:1:broken pipe\n", "error": "exit 2"}
    body, _ = call(agent_host, "grep", pattern="pipe")
    assert "some files could not be searched" in body


def test_instruction_preview_cannot_invent_a_filename():
    listing = "xx\n" + "x\n" * 394 + "AGENTS.md.backup\nCLAUDE.md"
    rec = {"preview": listing[:800]}
    assert instructions.pick_agents_name(instructions.listing_names(listing, rec)) == "CLAUDE.md"
    assert "AGENTS.md" not in instructions.listing_names("", rec)


def test_unlocated_diff_preserves_flag_lines(agent_host):
    put(agent_host, "file", "--flag\n++flag\n")
    body, _ = call(agent_host, "search_replace", path="file", old_string="--flag", new_string="++flag")
    assert "---flag\n+++flag" in body


def test_bmp_requires_a_header_not_just_bm(ssh_host):
    put(ssh_host, "fixture.bmp", "BMW cars are not images\n")
    assert call(ssh_host, "read_file", path="fixture.bmp")[0].startswith("1: BMW")
    assert file_images.image_magic(b"BM" + (58).to_bytes(4, "little") + bytes(8) + (40).to_bytes(4, "little"))
