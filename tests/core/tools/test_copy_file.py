"""copy_file: one file from a host to others, streamed through Fuse in chunks,
over fake machines (an SSH host and connectors). Nothing reaches a real host."""
import asyncio
import contextlib
import hashlib
import json
import os
import shlex
from types import SimpleNamespace

import pytest

from app import permissions, workspace
from app.chat_generation import tool_runner
from app.workspace_ops import copy as copy_ops
from tests.core.helpers import quick_user
from app import db
from tests.core.helpers import wait_until_async
from tests.core.tools._support import (CardUser, FakeConn, FakeConnector, FakeFS, FakeShell, Reply, _Handle, make_host,
                                        make_project, new_thread)

ROOT = "/srv/app"


@pytest.fixture
def lab(fresh_db, monkeypatch):
    """One user with an SSH host 'box', connectors 'pc' and 'pc2' (1.14.0), 'pc3' (1.16.0) and 'old' (1.13.0), each its
    own machine."""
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
    pc3 = machine("pc3", auth_type="agent", agent_os="linux", agent_version="1.16.0")
    old = machine("old", auth_type="agent", agent_os="linux", agent_version="1.13.0")

    async def connection(user_id, hid):
        return machines[int(hid)].conn

    async def call(user_id, hid, op, args, timeout=30, on_chunk=None):
        return await machines[int(hid)].connector(user_id, hid, op, args, timeout, on_chunk)

    def hash_part(command):
        part = shlex.split(command.split("; then sha256sum < ", 1)[1].split("; else ", 1)[0])[0]
        return Reply(hashlib.sha256(box.fs.read(part)).hexdigest() + "  -\n")

    original = box.shell._scripted
    monkeypatch.setattr(box.shell, "_scripted", lambda cmd: hash_part(cmd) if cmd.startswith("if command -v sha256sum ") else original(cmd))
    monkeypatch.setattr(ssh_pool, "connection", connection)
    monkeypatch.setattr(agent_hub, "call", call)
    return SimpleNamespace(uid=uid, box=box, pc=pc, pc2=pc2, pc3=pc3, old=old)


def copy(lab, bound, gate=None, **args):
    return asyncio.run(workspace.execute("copy_file", json.dumps(args), user_id=lab.uid,
                                         bound_host_id=bound.host_id, bound_cwd=ROOT, gate=gate))


def gate(lab, answer=None, *, unattended=False, scope=""):
    _, tid = new_thread(lab.uid)
    user = CardUser(lab.uid, tid, answer)
    return permissions.Gate(user_id=lab.uid, thread_id=tid, run_id="run-1", requester=None, unattended=unattended,
                            notify=user, cancel=None, scope=scope), user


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


def test_ssh_copy_leaves_original_when_destination_hash_differs(lab, monkeypatch):
    lab.pc.fs.write(f"{ROOT}/report.txt", b"new")
    lab.box.fs.write(f"{ROOT}/report.txt", b"old")
    original = lab.box.shell._scripted
    monkeypatch.setattr(lab.box.shell, "_scripted", lambda cmd:
                        Reply(hashlib.sha256(b"bad").hexdigest() + "  -\n")
                        if cmd.startswith("if command -v sha256sum ") else original(cmd))

    text, rec = copy(lab, lab.pc, path="report.txt", to_host="box")

    assert rec["status"] == "error" and "source SHA-256" in text
    assert lab.box.fs.read(f"{ROOT}/report.txt") == b"old" and not parts(lab.box.fs)


@pytest.mark.parametrize("change", ["created", "removed", "edited", "chmod", "link"])
def test_ssh_copy_refuses_a_destination_changed_before_publish(lab, monkeypatch, change):
    path = lab.pc.fs.write(f"{ROOT}/file", b"new")
    fs = lab.box.fs
    if change != "created":
        fs.write(path, b"old")
    scripted = lab.box.shell._scripted

    def modify_during_hash(cmd):
        if cmd.startswith("if command -v sha256sum "):
            if change == "removed":
                fs.nodes.pop(path)
            elif change == "link":
                fs.symlink(fs.write(f"{ROOT}/target", b"alt"), path)
            elif change == "chmod":
                fs.chmod(path, 0o600)
            else:
                fs.write(path, b"alt")  # same size as the old version
        return scripted(cmd)

    monkeypatch.setattr(lab.box.shell, "_scripted", modify_during_hash)
    text, rec = copy(lab, lab.pc, path="file", to_host="box")
    assert rec["status"] == "error" and "changed during the copy" in text and not parts(fs)
    if change == "removed":
        assert not fs.exists(path)
    elif change == "chmod":
        assert fs.mode(path) == 0o600 and fs.read(path) == b"old"
    else:
        assert fs.read(path) == b"alt"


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


def hold_chunks(m, want, wait_s):
    """Holds each chunk sent to m until `want` are in flight (or for wait_s), then lands them in offset order, as a
    1.16.0 connector does. Returns a list that holds the most seen in flight at once."""
    real = m.connector.op_write_binary
    flight, peak, full = [], [0], asyncio.Event()

    async def write_binary(args, on_chunk):
        if args.get("action") == "chunk":
            flight.append(args["offset"])
            peak[0] = max(peak[0], len(flight))
            if len(flight) >= want:
                full.set()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(full.wait(), wait_s)
            await wait_until_async(lambda: args["offset"] == min(flight))
            flight.remove(args["offset"])
        return await real(args, on_chunk)

    m.connector.op_write_binary = write_binary
    return peak


def test_a_1_16_connector_takes_several_chunks_at_once_and_an_older_one_one(lab):
    data = os.urandom(copy_ops.WRITE_CHUNK * 4 + 100)
    lab.box.fs.write(f"{ROOT}/a.bin", data)

    peak = hold_chunks(lab.pc3, copy_ops.WRITE_AHEAD, 5)
    text, rec = copy(lab, lab.box, path="a.bin", to_host="pc3")
    assert rec["status"] == "done", text
    assert lab.pc3.fs.read(f"{ROOT}/a.bin") == data and peak == [copy_ops.WRITE_AHEAD]

    peak = hold_chunks(lab.pc, copy_ops.WRITE_AHEAD, 0.05)  # time a second chunk would need to arrive
    text, rec = copy(lab, lab.box, path="a.bin", to_host="pc")
    assert rec["status"] == "done", text
    assert lab.pc.fs.read(f"{ROOT}/a.bin") == data and peak == [1]


def test_a_failed_chunk_on_a_1_16_connector_aborts_only_it(lab):
    data = os.urandom(copy_ops.WRITE_CHUNK * 6)
    lab.box.fs.write(f"{ROOT}/a.bin", data)
    real = lab.pc3.connector.op_write_binary

    async def flaky(args, on_chunk):
        if args.get("action") == "chunk" and args["offset"] == copy_ops.WRITE_CHUNK * 2:
            return {"ok": False, "exit": 1, "out": "", "err": "No space left on device", "error": "write_binary failed"}
        return await real(args, on_chunk)

    lab.pc3.connector.op_write_binary = flaky
    text, rec = copy(lab, lab.box, path="a.bin", to_host=["pc3", "pc"])

    actions = [a["action"] for op, a in lab.pc3.connector.calls if op == "write_binary"]
    assert rec["status"] == "error" and rec["error"] == "copy failed on pc3"
    assert "pc3: failed: No space left on device" in text and "pc: created /srv/app/a.bin" in text
    assert actions[-1] == "abort" and "commit" not in actions and not parts(lab.pc3.fs)
    assert lab.pc.fs.read(f"{ROOT}/a.bin") == data and not lab.pc3.fs.exists(f"{ROOT}/a.bin")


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


def test_copies_past_the_servers_limit_wait_for_a_free_slot(lab, monkeypatch):
    monkeypatch.setattr(copy_ops, "_copy_slots", asyncio.Semaphore(1))
    for name in ("a.bin", "b.bin"):
        lab.box.fs.write(f"{ROOT}/{name}", os.urandom(1000))
    actions = []
    real = lab.pc.connector.op_write_binary

    async def write_binary(args, on_chunk):
        if args["action"] == "commit":
            await asyncio.sleep(0.05)  # time for the other copy to start, were it allowed to
        actions.append(args["action"])
        return await real(args, on_chunk)

    lab.pc.connector.op_write_binary = write_binary

    async def both():
        return await asyncio.gather(*(
            workspace.execute("copy_file", json.dumps({"path": name, "to_host": "pc"}), user_id=lab.uid,
                              bound_host_id=lab.box.host_id, bound_cwd=ROOT, gate=None)
            for name in ("a.bin", "b.bin")))

    results = asyncio.run(both())

    assert [rec["status"] for _, rec in results] == ["done", "done"]
    assert actions == ["open", "chunk", "commit"] * 2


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


def test_an_approved_path_outside_the_root_copies_the_file_that_was_approved(lab):
    shared = os.urandom(5000)
    lab.box.fs.write("/srv/shared/a.bin", shared)
    lab.box.fs.symlink("/srv/shared", f"{ROOT}/link")

    for path in ("../shared/a.bin", "link/a.bin"):
        g, user = gate(lab, "allow")
        text, rec = copy(lab, lab.box, g, path=path, to_host="pc", to_path=f"got-{path[:4]}.bin")
        assert rec["status"] == "done", (path, text)
        assert rec["path"] == f"{ROOT}/{path}" if path.startswith("link") else rec["path"] == "/srv/shared/a.bin"
        assert lab.pc.fs.read(f"{ROOT}/got-{path[:4]}.bin") == shared and user.events


def test_a_copy_to_another_host_after_a_secret_read_in_run_code_asks(lab):
    g, _ = gate(lab, unattended=True, scope="job-1")
    permissions._taint(g)

    def review(cross_host):
        return asyncio.run(permissions.review(
            tool="copy_file", args={"path": "notes.txt", "copy_role": "source", "cross_host": cross_host},
            user_id=lab.uid, host_id=lab.box.host_id, host_alias="box", root=ROOT, windows=False, gate=g))

    assert review(False).allowed and not review(True).allowed


def test_a_copy_card_stores_no_grant(lab):
    g, user = gate(lab, "allow_host")
    verdict = asyncio.run(permissions.review(
        tool="copy_file", args={"path": "/opt/drop/x.bin", "copy_role": "dest", "content": "copied"},
        user_id=lab.uid, host_id=lab.pc.host_id, host_alias="pc", root=ROOT, windows=False, gate=g))

    assert verdict.allowed
    card = next(e for e in user.events if e.get("status") == "pending")
    assert card.get("grant_kind", "") == "" and card["tool"] == "copy_file"
    assert not db.fetchall("SELECT id FROM chat_permission_grants WHERE user_id=?", (lab.uid,))


def test_a_read_only_destination_project_takes_nothing(lab):
    make_project(lab.uid, lab.pc.host_id, ROOT, permission_mode="read_only")
    lab.box.fs.write(f"{ROOT}/a.bin", b"data")

    text, rec = copy(lab, lab.box, path="a.bin", to_host="pc")

    assert rec["status"] == "error" and "read-only" in text and not lab.pc.fs.exists(f"{ROOT}/a.bin")


def test_a_source_that_changes_mid_copy_leaves_nothing_behind(lab):
    lab.pc.fs.write(f"{ROOT}/live.log", os.urandom(400_000))
    real = lab.pc.connector.op_read_binary

    async def changing(args, on_chunk):
        reply = await real(args, on_chunk)
        if args.get("offset") == 0:
            lab.pc.fs.write(f"{ROOT}/live.log", os.urandom(400_000))
        return reply

    lab.pc.connector.op_read_binary = changing
    text, rec = copy(lab, lab.pc, path="live.log", to_host="box")

    assert rec["status"] == "error" and "changed while it was being copied" in text
    assert not lab.box.fs.exists(f"{ROOT}/live.log") and not parts(lab.box.fs)


def test_an_empty_file_and_a_missing_ssh_parent_are_fine(lab):
    lab.pc.fs.write(f"{ROOT}/empty", b"")

    text, rec = copy(lab, lab.pc, path="empty", to_host=["box", "pc2"], to_path="new/dir/empty")

    assert rec["status"] == "done", text
    assert lab.box.fs.read(f"{ROOT}/new/dir/empty") == b"" and lab.pc2.fs.read(f"{ROOT}/new/dir/empty") == b""


def test_every_destination_failing_reports_that_nothing_was_copied(lab):
    lab.box.fs.write(f"{ROOT}/a.bin", b"x" * 10)
    for m in (lab.pc, lab.pc2):
        m.connector.overrides["write_binary"] = {"ok": False, "exit": 1, "out": "", "err": "Permission denied",
                                                 "error": "Permission denied"}

    text, rec = copy(lab, lab.box, path="a.bin", to_host=["pc", "pc2"])

    assert rec["status"] == "error" and text.startswith("Did not copy") and rec["error"] == "copy failed on pc, pc2"


def test_timeout_during_commit_keeps_confirmed_hosts_errors_and_invalidates_caches(lab, monkeypatch):
    path = lab.box.fs.write(f"{ROOT}/AGENTS.md", b"updated")
    for machine in (lab.pc, lab.pc2, lab.pc3):
        workspace._agents_cache[lab.uid, machine.host_id, ROOT] = "stale"
    timeout = asyncio.timeout
    deadline = None

    def capture_deadline(seconds):
        nonlocal deadline
        timer = timeout(seconds)
        if seconds == copy_ops.COPY_DEADLINE_S:
            deadline = timer
        return timer

    monkeypatch.setattr(asyncio, "timeout", capture_deadline)
    committed, refused = asyncio.Event(), asyncio.Event()

    def intercept(machine):
        original = machine.connector.op_write_binary

        async def write_binary(args, on_chunk):
            if args["action"] == "commit":
                if machine is lab.pc2:
                    await committed.wait()
                    await refused.wait()
                    deadline.reschedule(0)
                    await asyncio.Event().wait()
                if machine is lab.pc3:
                    refused.set()
                    return {"ok": False, "err": "disk full"}
                committed.set()
            return await original(args, on_chunk)

        machine.connector.op_write_binary = write_binary

    for machine in (lab.pc, lab.pc2, lab.pc3):
        intercept(machine)
    text, rec = copy(lab, lab.box, path="AGENTS.md", to_host=["pc", "pc2", "pc3"])
    assert rec["status"] == "error" and "nothing was kept" not in text
    assert [d["status"] for d in rec["dests"]] == ["done", "error", "error"]
    assert "pc: created" in text and lab.pc.fs.read(path) == b"updated"
    assert "timed out" in rec["dests"][1]["error"] and "unknown" in text
    assert rec["dests"][2]["error"] == "disk full"
    assert not workspace._agents_cache and not parts(lab.pc2.fs) and not parts(lab.pc3.fs)


def test_a_stopped_copy_aborts_its_part_files(lab):
    lab.box.fs.write(f"{ROOT}/a.bin", os.urandom(copy_ops.WRITE_CHUNK * 2))
    real = lab.pc.connector.op_write_binary
    held = asyncio.Event()

    async def hang(args, on_chunk):
        if args.get("action") == "chunk":
            held.set()
            await asyncio.Event().wait()
        return await real(args, on_chunk)

    lab.pc.connector.op_write_binary = hang

    async def go():
        task = asyncio.ensure_future(workspace.execute("copy_file", json.dumps({"path": "a.bin", "to_host": "pc"}),
                                                       user_id=lab.uid, bound_host_id=lab.box.host_id, bound_cwd=ROOT))
        await wait_until_async(held.is_set)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert [a["action"] for op, a in lab.pc.connector.calls if op == "write_binary"][-1] == "abort"
    assert not parts(lab.pc.fs)


def test_a_part_file_goes_even_when_its_ssh_handle_never_closes(lab, monkeypatch):
    lab.pc.fs.write(f"{ROOT}/a.bin", b"data")

    async def full(self, data, offset=None):
        raise OSError("disk full")

    async def hang(self):
        await asyncio.Event().wait()

    monkeypatch.setattr(_Handle, "write", full)
    monkeypatch.setattr(_Handle, "close", hang)
    monkeypatch.setattr(copy_ops, "ABORT_S", 0.2)

    _, rec = copy(lab, lab.pc, path="a.bin", to_host="box")

    assert rec["status"] == "error" and not parts(lab.box.fs)


def test_to_host_must_be_one_to_eight_aliases(lab):
    lab.box.fs.write(f"{ROOT}/a.bin", b"x")
    for bad in ([f"h{i}" for i in range(9)], ["pc", 3], []):
        text, rec = copy(lab, lab.box, path="a.bin", to_host=bad)
        assert rec["status"] == "error" and "list of 1-8 host aliases" in text, bad


def test_a_destination_outside_the_roots_is_not_probed_before_it_is_approved(lab):
    lab.box.fs.write(f"{ROOT}/a.bin", b"x")
    lab.pc.fs.makedirs("/opt/data")
    g, _ = gate(lab, unattended=True)

    text, rec = copy(lab, lab.box, g, path="a.bin", to_host="pc", to_path="/opt/data")

    assert rec["status"] == "error"
    # The gate's own realpath probe runs for every tool; the directory probe (the stat script) must not.
    assert not [a for op, a in lab.pc.connector.calls if op == "exec" and "echo dmiss" in a.get("cmd", "")]


def test_directory_probes_overlap_but_finish_before_writing(lab, monkeypatch):
    lab.box.fs.write(f"{ROOT}/a.bin", b"binary")
    both = asyncio.Event()
    probes = []

    async def is_dir(leg, uid, path):
        probes.append(leg.alias)
        if len(probes) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 2)
        assert not parts(lab.pc.fs) and not parts(lab.pc2.fs)
        return False

    monkeypatch.setattr(copy_ops, "_is_dir", is_dir)
    text, rec = copy(lab, lab.box, path="a.bin", to_host=["pc", "pc2"], to_path="out.bin")
    assert rec["status"] == "done", text
    assert sorted(probes) == ["pc", "pc2"]
    for machine in (lab.pc, lab.pc2):
        assert machine.fs.read(f"{ROOT}/out.bin") == b"binary"


def test_a_link_to_the_source_on_its_own_host_is_the_source(lab):
    lab.box.fs.write(f"{ROOT}/x.bin", b"x")
    lab.box.fs.symlink(f"{ROOT}/x.bin", f"{ROOT}/link.bin")

    text, rec = copy(lab, lab.box, path="x.bin", to_host="box", to_path="link.bin")

    assert "is the source file itself" in text and lab.box.fs.read(f"{ROOT}/x.bin") == b"x"


def test_a_screenshot_on_another_host_is_read_in_place(lab):
    """read_file with host reads an image on any connected host, outside its root once approved: no copy needed."""
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (30, 10), "blue").save(out, format="PNG")
    lab.pc2.fs.write("/home/dev/Pictures/shot.png", out.getvalue())
    g, user = gate(lab, "allow")

    text, rec = asyncio.run(workspace.execute(
        "read_file", json.dumps({"path": "/home/dev/Pictures/shot.png", "host": "pc2"}), user_id=lab.uid,
        bound_host_id=lab.box.host_id, bound_cwd=ROOT, gate=g))

    assert rec["status"] == "done", text
    assert rec["host"] == "pc2" and (rec["image"]["width"], rec["image"]["height"]) == (30, 10)
    assert [e for e in user.events if e.get("status") == "pending"]  # outside pc2's root: one card
    assert not [op for op, _ in lab.pc2.connector.calls if op == "write_binary"]
