"""In-chat task drafts: nothing is created until the user confirms, the
draft is validated like a task, and only its owner resolves it once."""
import asyncio
import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from starlette.requests import Request

from app import chat_runs, chat_store, chat_tools, chats, db, schedules, stats, task_proposals
from app.schedules import ScheduleError
from tests.core.helpers import quick_user

from ._support import make_host, make_project


def thread(uid):
    return chats.resolve_thread_pk(uid, chats.create_thread(uid, model="offline", tools=[])["id"])


def draft(uid, pk, **spec):
    body = {"name": "standup", "prompt": "Summarize", "trigger": {"kind": "daily", "at": "09:00", "timezone": "UTC"}}
    body.update(spec)
    return task_proposals.create(uid, thread_id=pk, spec=body)


def test_a_draft_creates_nothing_until_confirmed(fresh_db):
    uid = quick_user()
    card = draft(uid, thread(uid))
    assert card["status"] == "pending" and card["kind"] == "task_save"
    assert card["model"] == "offline" and len(card["next_fires"]) == 5
    assert schedules.list_schedules(uid) == []
    saved = task_proposals.confirm(uid, card["id"])
    assert saved["status"] == "saved"
    [item] = schedules.list_schedules(uid)
    assert item["public_id"] == saved["schedule_id"] and item["cron_expr"] == "0 9 * * *"
    with pytest.raises(ScheduleError, match="not pending"):
        task_proposals.confirm(uid, card["id"])


@pytest.mark.parametrize("finish_first", [True, False])
def test_confirmation_refreshes_the_saved_and_chat_card_fire_times(fresh_db, monkeypatch, finish_first):
    uid = quick_user()
    pk = thread(uid)
    run = chat_store.start_turn(uid, pk, "make a task", None, None)["run"]
    now = datetime.fromisoformat("2027-01-01T09:00:00Z")
    monkeypatch.setattr(schedules, "utcnow", lambda: now)
    card = draft(uid, pk, trigger={"kind": "every", "every_minutes": 15})
    assert card["next_fires"][0] == "2027-01-01T09:15:00Z"
    reply = {"content": "Here", "permissions": [card]}
    if finish_first:
        chat_store.finish_run(run["id"], reply, "completed")
    now = datetime.fromisoformat("2027-01-01T09:07:00Z")
    saved = task_proposals.confirm(uid, card["id"])
    if not finish_first:
        chat_store.finish_run(run["id"], reply, "completed")
    [item] = schedules.list_schedules(uid)
    fires = schedules.preview_fires(item)
    assert fires[0] == "2027-01-01T09:22:00Z"
    assert saved["next_fires"] == task_proposals.get(uid, card["id"])["card"]["next_fires"] == fires
    permission = chats.get_thread(uid, pk)["messages"][-1]["permissions"][0]
    assert permission["status"] == "saved" and permission["next_fires"] == fires


def test_draft_uses_the_selected_zone_not_the_last_schedule(fresh_db):
    uid = quick_user()
    pk = thread(uid)
    daily = {"kind": "daily", "at": "09:00"}
    token = stats.display_zone.set(ZoneInfo("America/Denver"))
    try:
        prior = draft(uid, pk, trigger={**daily, "timezone": "Asia/Tokyo"})
        assert "Asia/Tokyo" in prior["when"]
        task_proposals.confirm(uid, prior["id"])
        card = draft(uid, pk, trigger=daily)
    finally:
        stats.display_zone.reset(token)
    saved = task_proposals.confirm(uid, card["id"])
    assert schedules.get_schedule(uid, saved["schedule_id"])["timezone"] == "America/Denver"
    assert "UTC" in draft(uid, pk, trigger=daily)["when"]


def test_task_tool_uses_the_browser_zone_or_requires_one_on_recovery(fresh_db):
    uid = quick_user()
    pk = thread(uid)
    body = {"name": "standup", "prompt": "Summarize", "trigger": {"kind": "daily", "at": "09:00"}}

    def propose(request):
        return asyncio.run(chat_tools.execute_tool(
            "propose_task", json.dumps(body), user_id=uid, thread_id=pk, coding=True, allowed_urls=set(),
            session={"allow_skill_author": True}, http_request=request))

    browser = Request({"type": "http", "headers": [(b"cookie", b"fuse_tz=Europe/Berlin")]})
    _, trace = propose(browser)
    assert "Europe/Berlin" in trace["card"]["when"]
    worker = chat_runs.internal_request(uid)
    text, trace = propose(worker)
    assert trace["status"] == "error" and "trigger.timezone" in text
    body["trigger"]["timezone"] = "UTC"
    _, trace = propose(worker)
    assert "UTC" in trace["card"]["when"]


def test_a_rejected_or_foreign_draft_cannot_be_confirmed(fresh_db):
    uid, other = quick_user(), quick_user("other@core.test")
    card = draft(uid, thread(uid))
    with pytest.raises(ScheduleError) as refused:
        task_proposals.confirm(other, card["id"])
    assert refused.value.status_code == 404
    assert task_proposals.reject(uid, card["id"])["status"] == "rejected"
    with pytest.raises(ScheduleError):
        task_proposals.confirm(uid, card["id"])
    assert schedules.list_schedules(uid) == []


def test_drafts_translate_every_trigger_kind(fresh_db):
    uid = quick_user()
    pk = thread(uid)
    weekly = task_proposals.to_schedule(uid, {"name": "w", "prompt": "p", "trigger": {
        "kind": "weekly", "at": "07:30", "weekdays": ["mon", "Friday"]}}, thread_id=pk)
    assert weekly["weekdays"] == 0b0010001 and weekly["builder"] == "weekly"
    every = task_proposals.to_schedule(uid, {"name": "e", "prompt": "p", "trigger": {"kind": "every",
                                             "every_minutes": 90}, "max_runs": 3}, thread_id=pk)
    assert every["every_seconds"] == 5400 and every["max_fires"] == 3
    host = make_host(uid)
    watch = task_proposals.to_schedule(uid, {"name": "x", "prompt": "p", "trigger": {"kind": "watch"}, "watch": {
        "host": "box", "command": "uptime", "condition": "changed", "every_minutes": 2}}, thread_id=pk)
    assert watch["watch"]["host_id"] == host and watch["watch"]["every_seconds"] == 120
    make_project(uid, host, name="api")
    proj = task_proposals.to_schedule(uid, {"name": "p", "prompt": "p", "trigger": {"kind": "daily", "at": "08:00"},
                                            "target": "project", "project": "API"}, thread_id=pk)
    assert proj["target"] == "project" and proj["project_id"]


def test_fractional_minutes_keep_their_seconds(fresh_db):
    uid = quick_user()
    pk = thread(uid)
    make_host(uid)
    watch = {"host": "box", "command": "uptime", "condition": "changed"}
    card = draft(uid, pk, trigger={"kind": "watch"}, watch={**watch, "every_minutes": 1.5, "cooldown_minutes": 7.5})
    assert "checked every 1 min 30 s" in card["watch_rule"] and card["watch_cooldown"] == 450
    with pytest.raises(ScheduleError, match="between 1 minute and 1 day"):
        draft(uid, pk, trigger={"kind": "watch"}, watch={**watch, "every_minutes": 0.5})
    with pytest.raises(ScheduleError, match="cooldown must be at least 5 min"):
        draft(uid, pk, trigger={"kind": "watch"}, watch={**watch, "cooldown_minutes": 4.6})


@pytest.mark.parametrize("spec, why", [
    ({"trigger": {"kind": "sometimes"}}, "trigger.kind"),
    ({"trigger": {"kind": "every", "every_minutes": "inf"}}, "must be a number"),
    ({"trigger": {"kind": "every", "every_minutes": 1e307}}, "must be a number"),
    ({"trigger": {"kind": "every", "every_minutes": 1}}, "frequent"),
    ({"trigger": {"kind": "every", "every_minutes": 7.5}}, "whole minutes"),
    ({"trigger": {"kind": "every", "every_minutes": 0}}, "whole minutes"),
    ({"trigger": {"kind": "every", "every_minutes": -15}}, "whole minutes"),
    ({"trigger": {"kind": "watch"}, "watch": {"host": "nope", "command": "uptime", "condition": "changed"}},
     "connector"),
    ({"target": "project", "project": "missing"}, "not found"),
])
def test_invalid_drafts_are_refused(fresh_db, spec, why):
    uid = quick_user()
    with pytest.raises(ScheduleError, match=why):
        draft(uid, thread(uid), **spec)
    assert db.fetchone("SELECT COUNT(*) AS n FROM task_proposals")["n"] == 0


def test_pending_drafts_are_capped_per_chat(fresh_db):
    uid = quick_user()
    pk = thread(uid)
    for n in range(task_proposals.PENDING_CAP_THREAD):
        draft(uid, pk, name=f"t{n}")
    with pytest.raises(ScheduleError, match="pending"):
        draft(uid, pk, name="one more")


def test_confirmation_can_retry_after_an_unexpected_error(fresh_db, monkeypatch):
    uid = quick_user()
    card = draft(uid, thread(uid))

    def fail(*args):
        raise RuntimeError("temporarily unavailable")

    with monkeypatch.context() as m:
        m.setattr(schedules, "create_schedule", fail)
        with pytest.raises(RuntimeError, match="temporarily unavailable"):
            task_proposals.confirm(uid, card["id"])
    assert task_proposals.confirm(uid, card["id"])["status"] == "saved"


def test_stale_resolution_expires(fresh_db):
    uid = quick_user()
    card = draft(uid, thread(uid))
    db.execute("UPDATE task_proposals SET status='resolving', resolved_at='2020-01-01T00:00:00Z' WHERE id=?",
               (card["id"],))
    assert task_proposals.get(uid, card["id"])["status"] == "expired"


def test_draft_card_keeps_the_full_prompt(fresh_db):
    uid = quick_user()
    prompt = "Summarize the weekly notes. " * 30 + "Include open questions."
    card = draft(uid, thread(uid), prompt=prompt, allow_coding=True)
    assert card["prompt"] == prompt and card["allow_coding"] is True


def test_a_stale_draft_expires(fresh_db):
    uid = quick_user()
    card = draft(uid, thread(uid))
    db.execute("UPDATE task_proposals SET created_at='2020-01-01T00:00:00Z' WHERE id=?", (card["id"],))
    assert task_proposals.get(uid, card["id"])["status"] == "expired"
