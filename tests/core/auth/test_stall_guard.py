"""The stall guard (app.main._stall_guard): a timer the event loop must keep
re-arming, which ends a server whose loop froze."""
import asyncio
import faulthandler
import io

from app import main


def test_the_stall_guard_rearms_while_the_loop_runs_and_disarms_when_stopped(monkeypatch):
    armed, disarmed = [], []
    monkeypatch.setattr(faulthandler, "cancel_dump_traceback_later", lambda: disarmed.append(True))
    monkeypatch.setattr(main, "_STALL_BEAT", 0.001)

    async def go():
        twice = asyncio.Event()

        def arm(limit, exit=False):
            armed.append((limit, exit))
            if len(armed) == 2:
                twice.set()

        monkeypatch.setattr(faulthandler, "dump_traceback_later", arm)
        task = asyncio.create_task(main._stall_guard(150))
        await asyncio.wait_for(twice.wait(), 5)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    assert set(armed) == {(150, True)}
    assert disarmed == [True]


def test_a_stderr_that_is_no_file_gets_no_stack_dumps(monkeypatch, tmp_path):
    for stream in (None, io.StringIO()):
        monkeypatch.setattr(main.sys, "stderr", stream)
        assert main._stderr_is_a_file() is False
    with open(tmp_path / "err.log", "w") as real:
        monkeypatch.setattr(main.sys, "stderr", real)
        assert main._stderr_is_a_file() is True
