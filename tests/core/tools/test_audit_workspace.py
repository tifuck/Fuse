"""Workspace races and ambiguous outcomes on recording hosts only."""
import asyncio
import json

import pytest
from fastapi import HTTPException

from app import agent_hub, ssh_pool, workspace
from app.web import chat
from app.workspace_ops import copy as copy_ops
from tests.core.tools import _support
from tests.core.tools.test_copy_file import ROOT, copy, lab, parts  # noqa: F401
from tests.core.tools.test_sftp_fixes import invoke


@pytest.mark.parametrize("machine", ["ssh_host", "agent_host"])
def test_instruction_file_past_the_listing_cap_is_still_loaded(machine, request):
    h = request.getfixturevalue(machine)
    for i in range(410):
        h.fs.write(f"{h.root}/{i:03d}", "")
    h.fs.write(f"{h.root}/AGENTS.md", "Keep the original.\n")
    report = {}
    assert asyncio.run(workspace.load_project_agents(h.uid, h.host_id, h.root, report)) == (
        "AGENTS.md", "Keep the original.")
    assert report["reason"] == "loaded"


def test_unavailable_stat_on_a_shortened_listing_is_not_a_confirmed_absence(ssh_host, monkeypatch):
    h = ssh_host
    h.fs.write(f"{h.root}/0", "")
    h.fs.write(f"{h.root}/AGENTS.md", "Keep this")
    monkeypatch.setattr(workspace, "_LIST_MAX_ENTRIES", 1)

    async def denied(self, path):
        raise PermissionError

    monkeypatch.setattr(_support.FakeSFTP, "lstat", denied)
    report = {}
    asyncio.run(workspace.load_project_agents(h.uid, h.host_id, h.root, report))
    assert report["reason"] == "host"


def test_two_editor_saves_of_one_revision_only_accept_one(ssh_host, monkeypatch):
    h = ssh_host
    path = h.fs.write(f"{h.root}/AGENTS.md", "Original\n")
    binding = (h.host_id, h.root, None)
    monkeypatch.setattr(chat, "_chat_auth", lambda request: ({"id": h.uid}, None))
    monkeypatch.setattr(chat, "_project_binding", lambda user, thread: binding)

    async def payload(request):
        return request

    monkeypatch.setattr(chat, "_json_object", payload)

    async def body():
        editor = json.loads((await chat._project_agents_payload({"id": h.uid}, *binding)).body)
        assert editor["body"] == "Original"

        async def save(text):
            try:
                return (await chat.chat_project_agents_put({**editor, "content": text}, "thread")).status_code
            except HTTPException as exc:
                return exc.status_code

        return await asyncio.gather(save("First"), save("Second"))

    statuses = asyncio.run(body())
    assert sorted(statuses) == [200, 409]
    assert h.fs.text(path) == ("First\n" if statuses[0] == 200 else "Second\n")


@pytest.mark.parametrize("linked", [False, True])
def test_same_size_edit_with_unchanged_attributes_is_not_lost(ssh_host, monkeypatch, linked):
    h = ssh_host
    path = h.fs.write(f"{h.root}/file", "one")
    if linked:
        h.fs.link(path, f"{h.root}/alias")
    read = _support._Handle.read

    async def racing_read(handle, n):
        data = await read(handle, n)
        if data == b"one":
            handle.node.data[:] = b"two"  # same SFTP size and timestamp
        return data

    monkeypatch.setattr(_support._Handle, "read", racing_read)
    text, rec = asyncio.run(invoke(h, "search_replace", path="file", old_string="one", new_string="new"))
    assert rec["status"] == "error" and "changed on disk" in text
    assert h.fs.read(path) == b"two"


def test_failed_recovery_after_stop_reports_truncation(ssh_host, monkeypatch):
    h = ssh_host
    path = h.fs.write(f"{h.root}/file", "original")
    h.fs.link(path, f"{h.root}/alias")
    writing, proceed = asyncio.Event(), asyncio.Event()

    async def write(handle, data):
        if data == b"original":
            raise OSError("restore failed")
        writing.set()
        await proceed.wait()

    async def body():
        task = asyncio.create_task(invoke(h, "write_file", path="file", content="replacement"))
        await writing.wait()
        task.cancel()
        proceed.set()
        return await task

    monkeypatch.setattr(_support._Handle, "write", write)
    text, rec = asyncio.run(body())
    assert rec["status"] == "error" and "may now be truncated" in text and "unknown" in text
    assert h.fs.read(path) == b""


def test_stalled_in_place_write_and_restore_both_have_deadlines(ssh_host, monkeypatch):
    h = ssh_host
    path = h.fs.write(f"{h.root}/file", "original")
    h.fs.link(path, f"{h.root}/alias")
    attempted = []

    async def stuck(handle, data):
        attempted.append(data)
        await asyncio.Event().wait()

    monkeypatch.setattr(_support._Handle, "write", stuck)
    monkeypatch.setattr(workspace, "_SFTP_REWRITE_S", 0)
    text, rec = asyncio.run(invoke(h, "write_file", path="file", content="replacement"))
    assert attempted == [b"replacement", b"original"]
    assert rec["status"] == "error" and "recovery failed" in text
    assert not ssh_pool._sftp_leases.get(h.conn)


def test_copy_detects_same_second_same_size_change_to_ssh_destination(lab, monkeypatch):
    path = lab.pc.fs.write(f"{ROOT}/file", b"new")
    lab.box.fs.write(path, b"old")
    lstat = _support.FakeSFTP.lstat

    async def coarse(sftp, name):
        attrs = await lstat(sftp, name)
        attrs.mtime_ns = None
        return attrs

    monkeypatch.setattr(_support.FakeSFTP, "lstat", coarse)
    scripted = lab.box.shell._scripted

    def race(command):
        if ".fuse-copy-" in command:
            lab.box.fs.nodes[path].data[:] = b"alt"
        return scripted(command)

    monkeypatch.setattr(lab.box.shell, "_scripted", race)
    text, rec = copy(lab, lab.pc, path="file", to_host="box")
    assert rec["status"] == "error" and "changed during the copy" in text
    assert lab.box.fs.read(path) == b"alt" and not parts(lab.box.fs)


def test_copy_rejects_same_second_change_to_an_ssh_source(lab, monkeypatch):
    path = lab.box.fs.write(f"{ROOT}/file", b"old")
    stat = _support._Handle.stat
    read = _support._Handle.read

    async def coarse(handle):
        attrs = await stat(handle)
        attrs.mtime_ns = None
        return attrs

    async def race(handle, n):
        data = await read(handle, n)
        handle.node.data[:] = b"new"
        return data

    monkeypatch.setattr(_support._Handle, "stat", coarse)
    monkeypatch.setattr(_support._Handle, "read", race)
    text, rec = copy(lab, lab.box, path="file", to_host="pc")
    assert rec["status"] == "error" and "changed while it was being copied" in text
    assert not lab.pc.fs.exists(path) and not parts(lab.pc.fs)


@pytest.mark.parametrize("ssh", [False, True])
def test_lost_commit_response_never_claims_nothing_was_copied(lab, monkeypatch, ssh):
    src, dest = (lab.pc, lab.box) if ssh else (lab.box, lab.pc)
    path = src.fs.write(f"{ROOT}/file", b"new")
    if ssh:
        rename = _support.FakeSFTP.rename

        async def lose_rename(sftp, old, new):
            await rename(sftp, old, new)
            raise EOFError("channel lost")

        monkeypatch.setattr(_support.FakeSFTP, "rename", lose_rename)
    else:
        write = dest.connector.op_write_binary

        async def lose_commit(args, on_chunk):
            reply = await write(args, on_chunk)
            if args["action"] == "commit":
                raise agent_hub.AgentError("agent timed out")
            return reply

        monkeypatch.setattr(dest.connector, "op_write_binary", lose_commit)
    text, rec = copy(lab, src, path="file", to_host=dest.alias)
    assert dest.fs.read(path) == b"new" and not parts(dest.fs)
    assert rec["status"] == "error" and text.startswith("No confirmed copy")
    assert "commit outcome unknown" in rec["dests"][0]["error"]


def test_stuck_ssh_source_close_releases_the_lease_after_publication(lab, monkeypatch):
    path = lab.box.fs.write(f"{ROOT}/file", b"data")
    closing = []

    async def close(handle):
        closing.append(handle)
        await asyncio.Event().wait()

    monkeypatch.setattr(_support._Handle, "close", close)
    monkeypatch.setattr(copy_ops, "ABORT_S", 0)
    text, rec = copy(lab, lab.box, path="file", to_host="pc")
    assert closing and not ssh_pool._sftp_leases.get(lab.box.conn)
    assert rec["status"] == "done" and lab.pc.fs.read(path) == b"data", text


@pytest.mark.parametrize("name,pattern", [("grep", "needle"), ("glob", "*.py")])
def test_missing_ssh_project_folder_is_not_a_search_miss(ssh_host, name, pattern):
    h = ssh_host
    text, rec = asyncio.run(workspace.execute(name, json.dumps({"pattern": pattern}), user_id=h.uid,
                                             bound_host_id=h.host_id, bound_cwd=f"{h.root}/missing"))
    assert rec["status"] == "error" and "missing" in text and not h.shell.reached

    h.shell.on(lambda cmd: "FUSE_DL" in cmd, out=workspace._SSH_BEGIN + "\n", code=1)
    text, rec = asyncio.run(invoke(h, name, pattern=pattern))
    assert rec["status"] == "done" and "no matches" in text
