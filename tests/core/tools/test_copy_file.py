"""copy_file: one file from a host to others, streamed through Fuse in chunks,
over fake machines (an SSH host and connectors). Nothing reaches a real host."""
import asyncio
import hashlib
import json
import os
from types import SimpleNamespace

import pytest

from app import permissions, workspace
from app.chat_generation import tool_runner
from app.workspace_ops import copy as copy_ops
from tests.core.helpers import quick_user
from tests.core.tools._support import CardUser, FakeConn, FakeConnector, FakeFS, FakeShell, make_host, new_thread

ROOT = "/srv/app"


@pytest.fixture
def lab(fresh_db, monkeypatch):
    """One user with an SSH host 'box', connectors 'pc' and 'pc2' (1.14.0) and 'old' (1.13.0), each its own machine."""
    from app import agent_hub, ssh_pool

    uid = quick_user()
    machines = {}

    def machine(alias, **kw):
        fs = FakeFS(home="/home/dev")
        fs.makedirs(ROOT)
        host_id = make_host(uid, alias, default_cwd=ROOT, **kw)
        shell = FakeShell(fs)
        machines[host_id] = SimpleNamespace(alias=alias, host_id=host_id, fs=fs, shell=shell,
                                            conn=FakeConn(fs, shell), connector=FakeConnector(fs, shell))
        return machines[host_id]

    box = machine("box")
    pc = machine("pc", auth_type="agent", agent_os="linux", agent_version="1.14.0")
    pc2 = machine("pc2", auth_type="agent", agent_os="linux", agent_version="1.14.0")
    old = machine("old", auth_type="agent", agent_os="linux", agent_version="1.13.0")

    async def connection(user_id, hid):
        return machines[int(hid)].conn

    async def call(user_id, hid, op, args, timeout=30, on_chunk=None):
        return await machines[int(hid)].connector(user_id, hid, op, args, timeout, on_chunk)

    monkeypatch.setattr(ssh_pool, "connection", connection)
    monkeypatch.setattr(agent_hub, "call", call)
    return SimpleNamespace(uid=uid, box=box, pc=pc, pc2=pc2, old=old)


def copy(lab, bound, **args):
    return asyncio.run(workspace.execute("copy_file", json.dumps(args), user_id=lab.uid,
                                         bound_host_id=bound.host_id, bound_cwd=ROOT))


def parts(fs):
    return [p for p in fs.nodes if ".fuse-copy-" in p]


def test_an_ssh_file_reaches_two_connectors_in_chunks_with_its_sha256(lab):
    data = os.urandom(copy_ops.WRITE_CHUNK * 2 + 12345)
    lab.box.fs.write(f"{ROOT}/dist/app.tar.gz", data)

    text, rec = copy(lab, lab.box, path="dist/app.tar.gz", to_host=["pc", "pc2"], to_path="drop/")

    assert rec["status"] == "done", text
    for m in (lab.pc, lab.pc2):
        assert m.fs.read(f"{ROOT}/drop/app.tar.gz") == data and not parts(m.fs)
        chunks = [a for op, a in m.connector.calls if op == "write_binary" and a["action"] == "chunk"]
        assert len(chunks) == 3 and all(len(c["data"]) <= 4 * copy_ops.WRITE_CHUNK // 3 + 4 for c in chunks)
    assert rec["sha256"] == hashlib.sha256(data).hexdigest() and rec["bytes"] == len(data)
    assert [d["host"] for d in rec["dests"]] == ["pc", "pc2"] and "pc: created /srv/app/drop/app.tar.gz" in text


def test_a_connector_file_overwrites_an_ssh_file_atomically_and_keeps_its_mode(lab):
    data = os.urandom(400_000)  # more than one read_binary chunk
    lab.pc.fs.write(f"{ROOT}/build.zip", data)
    lab.box.fs.write(f"{ROOT}/bin/build.zip", b"old", mode=0o755)

    text, rec = copy(lab, lab.pc, path="build.zip", to_host="box", to_path="bin")

    assert rec["status"] == "done", text
    assert lab.box.fs.read(f"{ROOT}/bin/build.zip") == data and lab.box.fs.mode(f"{ROOT}/bin/build.zip") == 0o755
    assert not parts(lab.box.fs) and "overwrote /srv/app/bin/build.zip (was 3 bytes)" in text
    reads = [a for op, a in lab.pc.connector.calls if op == "read_binary"]
    assert len(reads) == 3


def test_one_failed_destination_is_cleaned_up_and_the_others_still_get_the_file(lab):
    lab.box.fs.write(f"{ROOT}/a.bin", os.urandom(copy_ops.WRITE_CHUNK + 10))
    real = lab.pc2.connector.op_write_binary

    async def flaky(args, on_chunk):
        if args.get("action") == "chunk":
            return {"ok": False, "exit": 1, "out": "", "err": "No space left on device", "error": "write_binary failed"}
        return await real(args, on_chunk)

    lab.pc2.connector.op_write_binary = flaky
    text, rec = copy(lab, lab.box, path="a.bin", to_host=["pc", "pc2"])

    assert rec["status"] == "error" and rec["error"] == "copy failed on pc2"
    assert lab.pc.fs.exists(f"{ROOT}/a.bin") and not lab.pc2.fs.exists(f"{ROOT}/a.bin")
    assert not parts(lab.pc2.fs) and "pc2: failed: No space left on device" in text


def test_refusals_say_what_to_do_and_write_nothing(lab, monkeypatch):
    lab.box.fs.makedirs(f"{ROOT}/site")
    text, rec = copy(lab, lab.box, path="site", to_host="pc")
    assert rec["status"] == "error" and "is a directory; archive it first" in text

    lab.box.fs.write(f"{ROOT}/x.bin", b"12345")
    text, rec = copy(lab, lab.box, path="x.bin", to_host=["pc", "old"])
    assert "needs connector 1.14.0 or newer on old" in text and not lab.pc.connector.calls

    text, rec = copy(lab, lab.box, path="x.bin", to_host="box")
    assert "is the source file itself" in text

    monkeypatch.setattr(copy_ops, "COPY_MAX", 4)
    text, rec = copy(lab, lab.box, path="x.bin", to_host="pc")
    assert "copy_file copies up to 2 GB" in text
    assert not [a for op, a in lab.pc.connector.calls if op == "write_binary"]


def test_an_absolute_path_needs_to_path_on_a_host_of_another_os():
    with pytest.raises(workspace.WorkspaceError, match="pass to_path"):
        copy_ops.dest_raw("/tmp/a.zip", "", False, True, "win")
    assert copy_ops.dest_raw("dist/a.zip", "", False, True, "win") == "dist\\a.zip"
    assert copy_ops.dest_raw("dist/a.zip", "C:\\drop\\", False, True, "win") == "C:\\drop\\a.zip"


def test_a_secret_file_sent_to_another_host_asks_even_inside_the_roots(lab):
    _, tid = new_thread(lab.uid)

    def review(**args):
        gate = permissions.Gate(user_id=lab.uid, thread_id=tid, run_id="run-1", requester=None, unattended=True,
                                notify=CardUser(lab.uid, tid), cancel=None)
        return asyncio.run(permissions.review(tool="copy_file", args={"path": ".env", "copy_role": "source", **args},
                                              user_id=lab.uid, host_id=lab.box.host_id, host_alias="box", root=ROOT,
                                              windows=False, gate=gate))

    assert review(cross_host=False).allowed
    assert not review(cross_host=True).allowed


def test_a_copy_waits_for_earlier_changes_on_any_host_in_its_step(lab):
    """copy_file reads one host and writes others: a failure on another host stops it."""
    seen = []

    async def execute(name, arguments, **kw):
        args = json.loads(arguments)
        seen.append(name)
        if name == "run_terminal_command":
            return "ran", {"name": name, "status": "done", "exit_code": 2}
        return "ran", {"name": name, "status": "done"}

    class Connected:
        async def is_disconnected(self):
            return False

    calls = [{"id": "c0", "type": "function", "function": {"name": "run_terminal_command",
                                                          "arguments": json.dumps({"command": "tar czf a.tgz src", "host": "pc2"})}},
             {"id": "c1", "type": "function", "function": {"name": "copy_file",
                                                          "arguments": json.dumps({"path": "a.tgz", "to_host": ["pc"]})}}]

    async def go():
        jobs = None
        async for item in tool_runner.run_tools(
                calls, user_id=lab.uid, allowed_urls=set(), request=Connected(), completion_i=0, budgets={},
                execute_tool=execute, session={"coding": True, "bound_host_id": lab.box.host_id, "bound_cwd": ROOT}):
            if isinstance(item, list):
                jobs = item
        return jobs

    jobs = asyncio.run(go())
    assert seen == ["run_terminal_command"] and jobs[1].trace["kind"] == "not_run"


def test_run_code_copies_with_the_helper_and_orders_it_after_the_archive(lab):
    from tests.core.tools.test_code_mode import one_round

    lab.box.fs.write(f"{ROOT}/site.tgz", os.urandom(1000))
    h = SimpleNamespace(uid=lab.uid, host_id=lab.box.host_id, root=ROOT)
    text, jobs, _ = one_round(h, 'return await copy_file({path: "site.tgz", to_host: ["pc", "pc2"]});')

    assert "pc2: created /srv/app/site.tgz" in text, text
    assert lab.pc2.fs.read(f"{ROOT}/site.tgz") == lab.box.fs.read(f"{ROOT}/site.tgz")
    assert [j.name for j in jobs if j.parent] == ["copy_file"]
