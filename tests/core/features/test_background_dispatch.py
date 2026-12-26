"""Bounded scheduler lookahead, owner fairness and model preparation."""
import asyncio
from unittest.mock import AsyncMock, patch

from app import chat_runs, db, schedules, task_watches
from tests.core.helpers import quick_user, run_async, wait_until_async

from ._support import add_fire, clock, fire_row, make_host, stored
from .test_schedule_fires import SLOT, busy_scheduled_runs, hourly
from .test_task_watches import make_watch


def test_a_cooling_page_yields_to_the_next_owner_without_requeuing(fresh_db, monkeypatch):
    monkeypatch.setattr(schedules, "_DUE_PAGE", 2)
    monkeypatch.setattr(schedules, "_due_cursor", ("", 0))
    uid = quick_user()
    first = [hourly(uid, name=str(i)) for i in range(2)]
    for item in first:
        add_fire(item, SLOT, "skipped_capacity", started_at=SLOT)
    other = hourly(quick_user("other@core.test"))
    with clock("2030-03-04T07:00:10Z"):
        claimed, more, left, *_ = schedules._claim_due()
        assert not claimed and more and left == 50
        [(item, _)] = schedules._claim_due()[0]
        assert item["id"] == other["id"]
    assert all(fire_row(item["id"], SLOT)["started_at"] == SLOT for item in first)


def test_parallel_picks_use_only_free_slots_and_share_them_across_owners(fresh_db, monkeypatch):
    uid, other = quick_user(), quick_user("other@core.test")
    busy_scheduled_runs(uid, 1)
    tasks = [hourly(uid, name=str(n)) for n in range(8)]
    last = hourly(other)
    monkeypatch.setattr(schedules, "MAX_CONCURRENT_GLOBAL", 3)
    owners = []

    async def body():
        release = asyncio.Event()

        async def pick(model, *, user_id):
            owners.append(user_id)
            await release.wait()
            return object()

        with clock(SLOT), patch("app.sources.pick", pick), patch.object(chat_runs, "start", AsyncMock()):
            tick = asyncio.create_task(schedules.tick())
            try:
                await wait_until_async(lambda: len(owners) >= 2)
            finally:
                release.set()
                await tick

    run_async(body())
    assert sorted(owners) == sorted([uid, other])
    assert fire_row(last["id"], SLOT)["run_id"]
    assert fire_row(tasks[0]["id"], SLOT)["run_id"]
    assert fire_row(tasks[1]["id"], SLOT)["status"] == "skipped_capacity"
    assert all(stored(item["id"])["firing_at"] is None for item in tasks)


def test_paused_watch_page_cannot_block_later_checks(fresh_db, monkeypatch):
    monkeypatch.setattr(task_watches, "_DUE_PAGE", 1)
    monkeypatch.setattr(task_watches, "_due_cursor", ("", 0))
    uid = quick_user()
    host = make_host(uid)
    first, second = make_watch(uid, host), make_watch(uid, host)
    db.execute("UPDATE chat_schedules SET paused=1 WHERE id=?", (first["id"],))
    db.execute("UPDATE task_watches SET next_check_at='2020-01-01T00:00:00Z'")
    assert not task_watches._claim(1)
    [check] = task_watches._claim(1)
    assert check["id"] == second["id"]
