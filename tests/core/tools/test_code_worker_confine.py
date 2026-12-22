"""run_code's worker confinement fails closed.

_confine runs in the worker process; here it runs in-process against a fake
libc and fake os calls, so nothing unshares, changes root, drops privileges or
changes uid.
"""
import asyncio
import json
import os
import stat

import pytest

from app import code_mode, code_worker


class Fn:
    """A libc function: records its call, and takes argtypes/restype like ctypes'."""

    def __init__(self, libc, name):
        self.libc, self.name = libc, name

    def __call__(self, *args):
        self.libc.calls.append(self.name)
        return self.libc.results[self.name]


class Libc:
    def __init__(self, unshare=0, prctl=0):
        self.results = {"unshare": unshare, "prctl": prctl}
        self.calls = []
        self.unshare, self.prctl = Fn(self, "unshare"), Fn(self, "prctl")


def root_dir(mode=stat.S_IFDIR | 0o555, uid=0):
    return os.stat_result((mode, 0, 0, 2, uid, 0, 0, 0, 0, 0))


@pytest.fixture
def worker_os(monkeypatch):
    state = {"uid": 0, "stat": root_dir(), "entries": [], "exists": True, "chroot": None, "calls": []}
    monkeypatch.delenv("FUSE_CODE_UNCONFINED", raising=False)
    monkeypatch.setattr(code_worker.os, "getuid", lambda: state["uid"])
    monkeypatch.setattr(code_worker.os, "geteuid", lambda: state["uid"])
    monkeypatch.setattr(code_worker.os, "setgroups", lambda groups: None)
    monkeypatch.setattr(code_worker.os, "setgid", lambda gid: None)

    def setuid(uid):
        state["calls"].append("setuid")
        state["uid"] = uid

    def mkdir(path, mode):
        assert (path, mode) == (code_worker.CODE_ROOT, 0o555)
        state["calls"].append("mkdir")
        if state["exists"]:
            raise FileExistsError(path)

    def lstat(path):
        assert path == code_worker.CODE_ROOT
        return state["stat"]

    def chroot(path):
        if state["chroot"]:
            raise state["chroot"]
        state["calls"].append(f"chroot {path}")

    monkeypatch.setattr(code_worker.os, "setuid", setuid)
    monkeypatch.setattr(code_worker.os, "mkdir", mkdir)
    monkeypatch.setattr(code_worker.os, "lstat", lstat)
    monkeypatch.setattr(code_worker.os, "listdir", lambda path: state["entries"])
    monkeypatch.setattr(code_worker.os, "chroot", chroot)
    monkeypatch.setattr(code_worker.os, "chdir", lambda path: state["calls"].append(f"chdir {path}"))

    def use(libc):
        monkeypatch.setattr(code_worker.ctypes, "CDLL", lambda *a, **kw: libc)
        libc.calls = state["calls"]
        return libc

    state["use"] = use
    return state


def test_root_leaves_the_network_and_the_file_system_and_drops_to_nobody(worker_os):
    libc = worker_os["use"](Libc())
    assert code_worker._confine() is True
    assert libc.calls == ["unshare", "mkdir", f"chroot {code_worker.CODE_ROOT}", "chdir /", "prctl", "setuid"]
    assert worker_os["uid"] == 65534
    assert libc.unshare.argtypes and libc.prctl.argtypes and libc.prctl.restype is not None


def test_a_missing_root_is_made_read_only(worker_os):
    worker_os["exists"] = False
    worker_os["use"](Libc())
    assert code_worker._confine() is True


@pytest.mark.parametrize("libc", [Libc(unshare=-1), Libc(prctl=-1)])
def test_a_refused_namespace_or_no_new_privs_fails_closed(worker_os, libc):
    worker_os["use"](libc)
    assert code_worker._confine() is False
    assert worker_os["uid"] == 0  # no uid change after a refusal either


@pytest.mark.parametrize("change", [
    {"stat": root_dir(stat.S_IFLNK | 0o777)},
    {"stat": root_dir(uid=1000)},
    {"stat": root_dir(stat.S_IFDIR | 0o757)},
    {"stat": root_dir(stat.S_IFDIR | 0o575)},
    {"entries": ["etc"]},
    {"chroot": PermissionError("chroot")},
])
def test_a_root_directory_others_could_change_or_fill_fails_closed(worker_os, change):
    worker_os.update(change)
    libc = worker_os["use"](Libc())
    assert code_worker._confine() is False
    assert worker_os["uid"] == 0 and "prctl" not in libc.calls
    assert not any(c.startswith("chdir") for c in libc.calls)


@pytest.mark.parametrize("call", ["setgroups", "setgid", "setuid"])
def test_a_refused_privilege_drop_fails_closed(worker_os, monkeypatch, call):
    worker_os["use"](Libc())

    def refuse(*args):
        raise PermissionError(call)

    monkeypatch.setattr(code_worker.os, call, refuse)
    assert code_worker._confine() is False


def test_an_unprivileged_server_refuses_unless_the_parent_allows_it(worker_os, monkeypatch):
    libc = worker_os["use"](Libc())
    worker_os["uid"] = 1000
    assert code_worker._confine() is False
    monkeypatch.setenv("FUSE_CODE_UNCONFINED", "1")
    assert code_worker._confine() is True
    assert libc.calls == ["prctl", "prctl"]  # no namespace, root or uid of its own to change


def test_run_code_says_it_is_unavailable_and_stays_off_when_the_sandbox_cannot_be_set_up(monkeypatch):
    """The real worker, unprivileged as the suite is, without the parent's allowance, on a server that takes itself for root."""
    monkeypatch.setattr(code_mode, "UNCONFINED", False)
    monkeypatch.setattr(code_mode, "_no_sandbox", False)
    monkeypatch.setattr(code_mode.os, "getuid", lambda: 0)

    async def runner(name, args):
        raise AssertionError("no call may run")

    def run():
        return asyncio.run(code_mode.run(json.dumps({"code": "return 1", "description": "Return one"}), call=runner))

    assert code_mode.available()
    text, trace = run()
    assert (trace["status"], trace["kind"]) == ("error", "unavailable")
    assert text.startswith("Error: run_code cannot run on this server") and "use the tools directly" in text
    # No worker on this server can set it up either: the next run starts none.
    assert not code_mode.available()
    text, trace = run()
    assert trace["kind"] == "unavailable" and text.startswith("run_code is not available on this server")


def test_a_server_that_is_not_root_never_has_run_code(monkeypatch):
    monkeypatch.setattr(code_mode, "UNCONFINED", False)
    monkeypatch.setattr(code_mode, "_no_sandbox", False)
    monkeypatch.setattr(code_mode.os, "getuid", lambda: 10001)
    assert not code_mode.available()
    monkeypatch.setattr(code_mode.os, "getuid", lambda: 0)
    assert code_mode.available()


@pytest.mark.parametrize("first, offered", [
    (None, True),
    ({"ok": False, "error": "the code runner did not start"}, True),
    ("slow", True),
    ({"ok": False, "error": code_worker.SANDBOX_FAILED, "logs": "", "kind": "unavailable"}, False),
])
def test_the_probe_turns_run_code_off_only_when_a_worker_says_its_sandbox_failed(monkeypatch, first, offered):
    monkeypatch.setattr(code_mode, "_no_sandbox", False)
    monkeypatch.setattr(code_mode, "PROBE_S", 0.01)
    killed = []

    async def start(self):
        if first == "slow":
            await asyncio.Event().wait()
        return first

    monkeypatch.setattr(code_mode._Kernel, "start", start)
    monkeypatch.setattr(code_mode._Kernel, "kill", lambda self, reason: killed.append(self))
    asyncio.run(code_mode.probe())
    assert code_mode.available() is offered and len(killed) == 1
