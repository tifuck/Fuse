"""Cancellation, edit budgets and search boundaries on a recording SSH host."""
import asyncio
import json

import pytest

from app import workspace
from tests.core.tools import _support


def invoke(h, tool, **args):
    return workspace.execute(tool, json.dumps(args), user_id=h.uid, bound_host_id=h.host_id, bound_cwd=h.root)


def test_cancelling_a_truncated_write_drains_it_and_restores_both_names(ssh_host, monkeypatch):
    h = ssh_host
    path = h.fs.write(f"{h.root}/file", "original")
    alias = f"{h.root}/link"
    h.fs.link(path, alias)
    writing, proceed, restoring, finish = (asyncio.Event() for _ in range(4))
    write = _support._Handle.write

    async def held(handle, data):
        if data == b"replacement":
            writing.set()
            await proceed.wait()
        else:
            restoring.set()
            await finish.wait()
        await write(handle, data)

    monkeypatch.setattr(_support._Handle, "write", held)

    async def body():
        task = asyncio.create_task(invoke(h, "write_file", path="file", content="replacement"))
        await writing.wait()
        assert h.fs.read(path) == b""
        task.cancel()
        proceed.set()
        await restoring.wait()
        task.cancel()
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(body())
    assert h.fs.read(path) == h.fs.read(alias) == b"original"


def test_in_place_write_requires_a_complete_recovery_copy(ssh_host, monkeypatch):
    h = ssh_host
    path = h.fs.write(f"{h.root}/file", "original")
    h.fs.link(path, f"{h.root}/link")

    async def unreadable(handle, n):
        raise PermissionError

    monkeypatch.setattr(_support._Handle, "read", unreadable)
    text, rec = asyncio.run(invoke(h, "write_file", path="file", content="replacement"))
    assert rec["status"] == "error" and "permission denied" in text
    assert h.fs.read(path) == b"original"


def test_each_edit_must_fit_before_the_next_can_shrink_it(ssh_host, monkeypatch):
    h = ssh_host
    path = h.fs.write(f"{h.root}/file", "x" * 20)
    monkeypatch.setattr(workspace, "_REPLACE_FILE_MAX", 32)
    text, rec = asyncio.run(invoke(h, "search_replace", path="file", edits=[
        {"old_string": "x", "new_string": "é", "replace_all": True},
        {"old_string": "é", "new_string": "y", "replace_all": True},
    ]))
    assert rec["status"] == "error" and "edit 1 of 2: replacement too large" in text
    assert h.fs.read(path) == b"x" * 20


def test_replace_all_accounts_for_per_match_crlf_bytes(ssh_host, monkeypatch):
    h = ssh_host
    path = h.fs.write(f"{h.root}/file", "xx\r\nx\nx")
    expected = b"z\r\nz\r\n\r\nz\n\nz\r\n"
    args = dict(path="file", old_string="x", new_string="z\n", replace_all=True)
    monkeypatch.setattr(workspace, "_REPLACE_FILE_MAX", len(expected) - 1)
    text, rec = asyncio.run(invoke(h, "search_replace", **args))
    assert rec["status"] == "error" and "replacement too large" in text
    assert h.fs.text(path) == "xx\r\nx\nx"

    monkeypatch.setattr(workspace, "_REPLACE_FILE_MAX", len(expected))
    text, rec = asyncio.run(invoke(h, "search_replace", **args))
    assert rec["status"] == "done" and "4 replacements" in text
    assert h.fs.read(path) == expected


def test_dense_edit_reports_only_ten_locations(ssh_host):
    h = ssh_host
    h.fs.write(f"{h.root}/file", "x\n" * 10000)
    text, rec = asyncio.run(invoke(h, "search_replace", path="file", old_string="x", new_string="y"))
    assert rec["status"] == "error"
    assert "10000 occurrences, at lines 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, …" in text


@pytest.mark.parametrize("context", [0, 2])
def test_ripgrep_probes_one_more_match_in_a_single_file(ssh_host, context):
    h = ssh_host
    h.shell.on(lambda cmd: " -m 3 " in cmd, out="a:1:x\na:2:x\na:3:x\n")
    text, rec = asyncio.run(invoke(h, "grep", path="a", pattern="x", max_matches=2, context=context))
    assert rec["status"] == "done" and "showing the first 2 matches" in text
    assert "a:2:x" in text and "a:3:x" not in text
