import asyncio
from types import SimpleNamespace

from app import db, workspace
from app.workspace_ops.previews import _multi_diff
from tests.core.tools._support import FakeProcess, Reply


def test_capped_ssh_drains_both_streams(monkeypatch):
    monkeypatch.setattr(workspace, "_SSH_OUT_MAX", 8)
    proc = FakeProcess(Reply("hello world\n", "ordinary diagnostics\n"))

    async def start(command):
        assert command == "printf hello"
        return proc

    result = asyncio.run(workspace._ssh_capped_run(SimpleNamespace(create_process=start), "printf hello", 1))

    assert (result.stdout, result.stderr, result.exit_status) == ("hello wo", "ordinary", 0)
    assert result.stdout_clipped and not any(proc.buffers.values())


def test_realpath_omits_unrepresentable_name_without_losing_later_path(monkeypatch):
    monkeypatch.setattr(db, "fetchone", lambda *args: None)

    async def run(_uid, _host, command, *_args, **_kwargs):
        assert "/srv/note" not in command
        assert "/srv/app" in command
        return SimpleNamespace(stdout="__fuse_realpath__\n/srv/app\n")

    monkeypatch.setattr(workspace, "_run_remote", run)
    assert asyncio.run(workspace._realpaths(1, 1, ["/srv/note\n2026", "/srv/app"])) == [None, "/srv/app"]


def test_large_edit_diff_is_omitted():
    before = "ordinary line\n" * 4000
    assert _multi_diff("notes.txt", before, before + "last line\n") == ""
