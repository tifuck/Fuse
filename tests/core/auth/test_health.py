"""/v1/health: what makes the server unhealthy, what only degrades it, and what
its unauthenticated callers cost."""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app import main
from tests.core.helpers import wait_until, wait_until_async


@pytest.fixture
def serving(monkeypatch):
    """A worker whose critical loops all run, with its database checks counted."""
    checks = []

    def database():
        checks.append(1)
        return True, True

    monkeypatch.setattr(main, "_database_health", database)
    monkeypatch.setattr(main, "_database_check", None, raising=False)
    state = SimpleNamespace(refresh_healthy=True, refresh_errors=[], walk_healthy=True, walk_errors=[])
    for name in main._CRITICAL_LOOPS:
        setattr(state, name + "_beat", float("inf"))  # always recent, until a test ages it
        setattr(state, ("usage_walk" if name == "walk" else name) + "_task", SimpleNamespace(done=lambda: False))
    monkeypatch.setattr(main.app, "state", state)
    return checks


def test_a_failed_provider_refresh_degrades_the_server_without_making_it_unhealthy(web, serving):
    state = main.app.state
    state.refresh_healthy = state.walk_healthy = False
    state.refresh_errors = ["openrouter catalog: HTTPStatusError"]
    res = web.get("/v1/health")
    assert (res.status_code, res.json()["ok"]) == (200, True)
    background = res.json()["background"]
    assert (background["running"], background["healthy"], background["error_count"]) == (True, False, 1)

    state.schedules_beat = float("-inf")
    res = web.get("/v1/health")
    assert (res.status_code, res.json()["ok"], res.json()["background"]["running"]) == (503, False, False)


def test_a_usage_walk_that_keeps_failing_still_counts_as_running(monkeypatch):
    monkeypatch.setattr(main, "walk_next", AsyncMock(side_effect=RuntimeError("provider down")))
    app = SimpleNamespace(state=SimpleNamespace())

    async def go():
        task = asyncio.create_task(main._usage_walk_loop(app))
        await wait_until_async(lambda: hasattr(app.state, "walk_beat"))
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    asyncio.run(go())
    assert app.state.walk_healthy is False


def test_health_callers_share_one_database_check(serving, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def slow():
        serving.append(1)
        entered.set()
        release.wait(5)
        return True, True

    monkeypatch.setattr(main, "_database_health", slow)

    async def go():
        gone = asyncio.create_task(main._health_state())
        await asyncio.to_thread(wait_until, entered.is_set)
        rest = [asyncio.create_task(main._health_state()) for _ in range(4)]
        await asyncio.sleep(0)
        gone.cancel()  # one caller leaving does not end the check for the others
        await asyncio.gather(gone, return_exceptions=True)
        release.set()
        assert all([state[0] for state in await asyncio.gather(*rest)])
        assert (await main._health_state())[0] and len(serving) == 1
        monkeypatch.setattr(main, "_HEALTH_FRESH", -1)
        await main._health_state()
        assert len(serving) == 2

    asyncio.run(go())
