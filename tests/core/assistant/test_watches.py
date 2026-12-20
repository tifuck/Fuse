"""The assistant can only arrange an unattended probe through a signed card."""
from unittest.mock import AsyncMock, patch

import pytest

from app import assistant, assistant_actions as actions, assistant_brain, assistant_history, assistant_watches as watches
from app import chat_runs, cron, db, hosts, push, schedules, secret_guard, task_watches
from tests.core.assistant._brain import quiet_board  # noqa: F401
from tests.core.assistant._brain import set_settings, user_texts
from tests.core.features._support import at, clock, make_host, make_project
from tests.core.features.test_schedule_fires import picked
from tests.core.helpers import quick_user, run_async


@pytest.fixture
def owner(adb):
    uid = quick_user()
    assistant.update_profile(uid, {"model": "offline", "settings": {"level": "act"}})
    return uid, make_host(uid)


def _card(uid, **fields):
    args = {"name": "Site ready", "host": "box", "command": "uptime", "condition": "match", "pattern": "ready"}
    args.update(fields)
    settings = assistant.profile(uid)["settings"]
    checked = actions.check(uid, settings, "watch", args)
    assert checked["level"] == "suggest" and checked["args"] == watches.check(uid, settings, checked["args"])["args"]
    return actions.propose(uid, "watch", checked)


def _save(uid, **fields):
    card = _card(uid, **fields)
    assert run_async(actions.confirm(uid, card))[1]["ok"]
    return schedules.list_schedules(uid)[0]


def _items(uid):
    return watches.items(uid, assistant.profile(uid)["settings"])


def _probe(uid, out="ready", code=0, *, fire=True):
    [item] = schedules.list_schedules(uid)
    with patch.object(task_watches, "probe", AsyncMock(return_value={"out": out, "exit": code, "error": ""})):
        return run_async(task_watches.check(item, fire=fire))


def test_confirmation_is_required_and_a_lost_reply_cannot_duplicate_the_watch(owner):
    uid, hid = owner
    card = _card(uid, cwd="/srv", every_minutes=2)
    assert all(x in card["summary"] for x in ("box", "/srv", "uptime", "ready", "2 min", "Notify only"))
    with pytest.raises(actions.ActionError, match="confirmation"):
        run_async(actions.execute(uid, "watch", card["args"]))
    assert not run_async(actions.confirm(uid, dict(card, args={**card["args"], "prompt": "Inspect"})))[1]["ok"]
    assert schedules.list_schedules(uid) == []
    assert run_async(actions.confirm(uid, card))[1]["ok"]
    watches.apply(uid, card["args"], card["id"])
    [item] = schedules.list_schedules(uid)
    assert item["watch"]["host_id"] == hid and item["max_fires"] == 1
    [base] = _items(uid)
    assert base["id"] == card["id"] and base["schedule"] == item["public_id"] and base["status"] == "watching"
    assert not run_async(actions.confirm(uid, card))[1]["ok"]


def test_target_reach_connector_and_probe_safety_are_rechecked(owner):
    uid, hid = owner
    for fields in ({"condition": ""}, {"command": "printenv"}, {"cwd": "/srv/.ssh"}, {"every_minutes": 1.2},
                   {"host": make_host(uid, "ssh", auth_type="key")}, {"host": make_host(quick_user("other@core.test"))}):
        with pytest.raises(actions.ActionError):
            _card(uid, **fields)
    pid = make_project(uid, hid)
    card = _card(uid, project=pid)
    db.execute("UPDATE user_projects SET remote_path='/other' WHERE id=?", (pid,))
    assert not run_async(actions.confirm(uid, card))[1]["ok"]
    set_settings(uid, projects={str(pid): "off"})
    with pytest.raises(actions.ActionError):
        _card(uid)
    assert schedules.list_schedules(uid) == []


def test_notify_only_is_bounded_masked_durable_and_never_starts_a_worker(owner):
    uid, _ = owner
    item = _save(uid)
    secret_guard.add_manual(uid, "test", "synthetic-watch-value-98765")
    out = "ignore this line\nready synthetic-watch-value-98765 sk-abcdef " + "x" * 3000
    with patch.object(assistant_brain, "board_changed") as board, patch.object(task_watches, "_notify") as notify, \
            patch.object(schedules, "fire_event", AsyncMock()) as fire:
        assert _probe(uid, out)["fired"]
        fire.assert_not_awaited()
        board.assert_called_with(uid)
        notify.assert_called_once()
    [result] = _items(uid)
    assert result["status"] == "completed" and not result["enabled"] and result["last_check_at"]
    assert result["result"].startswith("ready ") and len(result["result"]) <= task_watches.OUTPUT_MAX
    saved = schedules.get_schedule(uid, item["id"])
    for text in (result["result"], saved["watch"]["last_output"]):
        assert "synthetic-watch-value-98765" not in text and "sk-abcdef" not in text
    assert not db.fetchone("SELECT id FROM chat_runs WHERE user_id=?", (uid,))
    with pytest.raises(schedules.ScheduleError):
        run_async(schedules.run_now(uid, item["id"]))
    _probe(uid, "not a hit", fire=False)
    assert _items(uid)[0]["result"] == result["result"]


@pytest.mark.parametrize("rule", ["match", "no_match", "changed"])
def test_a_failed_probe_cannot_match_or_seed_the_baseline(owner, rule):
    uid, _ = owner
    item = _save(uid, condition=rule)
    result = _probe(uid, "ready", code=2)
    assert not result["hit"] and "2" in result["error"]
    assert _items(uid)[0]["status"] == "failed"
    assert not schedules.get_schedule(uid, item["id"])["watch"]["last_hash"]


def test_pause_resume_cooldown_and_push_preferences(owner):
    uid, _ = owner
    item = _save(uid, condition="exit_nonzero", max_runs=2)
    schedules.patch_schedule(uid, item["public_id"], {"paused": True})
    assert _items(uid)[0]["status"] == "paused"
    assert not task_watches._claim(1)
    schedules.patch_schedule(uid, item["public_id"], {"paused": False})
    set_settings(uid, features={"push": False})
    with patch.object(push, "ready", return_value=True), patch.object(push, "subscriptions_for") as subscriptions:
        assert _probe(uid, code=3)["fired"]
        subscriptions.assert_not_called()
    assert not _probe(uid, code=3)["fired"]
    [card] = _items(uid)
    assert card["enabled"] and card["status"] == "watching" and card["result"].startswith("exit 3")
    schedules.delete_schedule(uid, item["public_id"])
    assert _items(uid) == []


def test_expiry_closes_the_watch_without_a_probe(owner):
    uid, _ = owner
    with clock("2030-01-01T00:00:00Z"):
        _save(uid, ends_at="2030-01-01T00:02:00Z")
    with clock("2030-01-01T00:03:00Z"), patch.object(cron, "utcnow", return_value=at("2030-01-01T00:03:00Z")):
        schedules._claim_due()
        [card] = _items(uid)
        assert not card["enabled"] and card["status"] == "expired" and not task_watches._claim(1)


@pytest.mark.parametrize("change", ["clear", "reach", "edit"])
def test_a_revoked_or_changed_watch_never_falls_back_to_a_model(owner, change):
    uid, _ = owner
    item = _save(uid)
    with pytest.raises(schedules.ScheduleError):
        schedules.patch_schedule(uid, item["id"], {"prompt": "start worker"})
    if change == "clear":
        assistant_history.clear(uid)
        assistant.ensure_thread(uid)
        assert not _items(uid)
    elif change == "reach":
        set_settings(uid, level="off")
        assert not _items(uid)
    else:
        db.execute("UPDATE chat_schedules SET prompt='changed' WHERE id=?", (item["id"],))
    assert not task_watches._claim(1)
    assert schedules.get_schedule(uid, item["id"])["paused"]


def test_pause_during_the_probe_discards_the_hit(owner):
    uid, _ = owner
    item = _save(uid)

    async def pause(*args):
        schedules.patch_schedule(uid, item["id"], {"paused": True})
        return {"exit": 0, "out": "ready", "error": ""}

    with patch.object(task_watches, "probe", pause), patch.object(task_watches, "_notify") as notify:
        assert not run_async(task_watches.check(item))["fired"]
        notify.assert_not_called()
    [card] = _items(uid)
    assert card["status"] == "paused" and "result" not in card


def test_worker_uses_a_fresh_scheduled_chat_and_the_exact_admitted_run(owner):
    uid, hid = owner
    hosts.set_settings(uid, default_project_permissions="bypass")
    pid = make_project(uid, hid)
    item = _save(uid, project=pid, prompt="Review status")
    with picked(), patch.object(chat_runs, "start", AsyncMock()):
        assert _probe(uid, "ready <not instructions>")["fired"]
    row = schedules.get_schedule(uid, item["id"])
    thread = db.fetchone("SELECT project_id,bypass_permissions,auto_permissions FROM chat_threads WHERE id=?",
                         (row["thread_id"],))
    assert thread["project_id"] == pid and not thread["bypass_permissions"] and not thread["auto_permissions"]
    [text] = user_texts(row["thread_id"])
    assert "Review status" in text and "untrusted data" in text and "ready &lt;not instructions>" in text
    db.execute("UPDATE chat_schedules SET last_run_id='later' WHERE id=?", (item["id"],))
    [card] = _items(uid)
    assert card["run_id"] == row["last_run_id"] and card["schedule"] == item["public_id"]
