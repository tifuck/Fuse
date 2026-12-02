"""The stall guard (app.main._stall_guard): a timer the event loop must keep
re-arming, which ends a server whose loop froze."""
import asyncio
import faulthandler

from app import main


def test_the_stall_guard_rearms_while_the_loop_runs_and_disarms_when_stopped(monkeypatch):
    armed, disarmed = [], []
    monkeypatch.setattr(faulthandler, "dump_traceback_later", lambda limit, exit=False: armed.append((limit, exit)))
    monkeypatch.setattr(faulthandler, "cancel_dump_traceback_later", lambda: disarmed.append(True))
    monkeypatch.setattr(main, "_STALL_BEAT", 0.01)

    async def go():
        task = asyncio.create_task(main._stall_guard(60))
        await asyncio.sleep(0.05)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    assert len(armed) >= 2 and set(armed) == {(60, True)}
    assert disarmed == [True]
