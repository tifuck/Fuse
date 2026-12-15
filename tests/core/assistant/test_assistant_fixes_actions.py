"""A confirmation applies only to the work the user saw, at most once."""
from unittest.mock import AsyncMock, Mock

import pytest

from app import (assistant, assistant_actions, chat_output, chat_queue, chat_recovery, chat_run_state,
                 chat_runs, chats, db, schedules, task_watches)
from tests.core.assistant._brain import quiet_board  # noqa: F401
from tests.core.assistant._brain import chat, no_runs, set_settings, user_texts
from tests.core.helpers import quick_user, run_async


def _proposal(uid, action, **args):
    settings = set_settings(uid, level="suggest")
    checked = assistant_actions.check(uid, settings, action, args)
    return assistant_actions.propose(uid, action, checked)


@pytest.mark.parametrize("coding", [True, False])
def test_task_confirmation_survives_stream_and_durable_transcript(coding):
    fields = {"prompt": "p" * schedules.PROMPT_MAX, "watch_command": "c" * task_watches.COMMAND_MAX,
              "watch_cwd": "/" + "x" * (task_watches.CWD_MAX - 1), "watch_cooldown": 900,
              "allow_coding": coding, "watch_rule": "changed", "watch_host": "box"}
    output = chat_output.Output({})
    output.apply({"fuse": {"event": "permission", "kind": "task_save", "id": "task", **fields}})
    message = {"role": "assistant", "content": "", "permissions": output.message["permissions"]}
    saved = chats.parse_messages([message], strict=True)
    [card] = chats.parse_messages(saved)[0]["permissions"]
    assert {key: card[key] for key in fields} == fields


@pytest.mark.parametrize("action,status", [("stop_run", "running"), ("resume_run", "interrupted")])
@pytest.mark.parametrize("when", ["before_confirm", "after_check"])
def test_a_run_proposal_cannot_act_on_its_successor(adb, monkeypatch, action, status, when):
    uid = quick_user()
    _, public = chat(uid)
    old, new = ({"id": ident, "status": status} for ident in ("first", "next"))
    roots = Mock(side_effect=[old, new] if when == "before_confirm" else [old, old, new])
    monkeypatch.setattr(chat_run_state, "thread_root_run", roots)
    cancel, resume = AsyncMock(), Mock()
    monkeypatch.setattr(chat_runs, "cancel_wait", cancel)
    monkeypatch.setattr(chat_recovery, "resume_run", resume)
    card = _proposal(uid, action, chat=public)
    assert card["args"]["run_id"] == "first"
    assert "changed" in run_async(assistant_actions.confirm(uid, card))[1]["error"]
    cancel.assert_not_called()
    resume.assert_not_called()


def test_a_stop_without_a_run_cannot_cancel_a_future_turn(adb, monkeypatch):
    uid = quick_user()
    pk, public = chat(uid)
    card = _proposal(uid, "stop_run", chat=public)
    chat_run_state.start_turn(uid, pk, "new", None, None)
    cancel = AsyncMock()
    monkeypatch.setattr(chat_runs, "cancel_wait", cancel)
    assert not run_async(assistant_actions.confirm(uid, card))[1]["ok"]
    cancel.assert_not_called()


def test_assistant_stop_holds_the_queue_before_cancellation(adb, monkeypatch):
    uid = quick_user()
    pk, public = chat(uid)
    run = chat_run_state.start_turn(uid, pk, "first", None, None)["run"]
    chat_queue.put(uid, pk, {"id": "waiting", "text": "later"})
    observed = []

    async def cancel(user_id, run_id, *, tree, by_user):
        observed.append((user_id, run_id, tree, by_user, chat_queue.next_item(uid, pk)))

    monkeypatch.setattr(chat_runs, "cancel_wait", cancel)
    card = _proposal(uid, "stop_run", chat=public)
    assert run_async(assistant_actions.confirm(uid, card))[1]["ok"]
    assert observed == [(uid, run["id"], True, True, None)]
    assert db.fetchone("SELECT held FROM chat_queue WHERE thread_id=?", (pk,))["held"]


@pytest.mark.parametrize("mode", ["queue", "steer", "new"])
def test_post_commit_start_failure_does_not_send_twice(adb, monkeypatch, mode):
    uid = quick_user()
    pk, public = chat(uid)
    if mode == "steer":
        chat_run_state.start_turn(uid, pk, "first", None, None)
    card = (_proposal(uid, "start_chat", text="once") if mode == "new" else
            _proposal(uid, "send_to_chat", chat=public, text="once", mode=mode))
    start = no_runs(monkeypatch)
    start.side_effect = RuntimeError("worker unavailable")
    assert not run_async(assistant_actions.confirm(uid, card))[1]["ok"]
    start.side_effect = None
    assert run_async(assistant_actions.confirm(uid, card))[1]["error"] == "already done"
    threads = db.fetchall("SELECT id FROM chat_threads WHERE user_id=?", (uid,))
    assert len(threads) == (2 if mode == "new" else 1)
    assert sum(text.endswith("\nonce") for t in threads for text in user_texts(t["id"])) == 1
    assert chat_queue.next_item(uid, pk) is None


def test_retry_after_create_reuses_the_chat(adb, monkeypatch):
    uid = quick_user()
    assistant.update_profile(uid, {"model": "offline"})
    card = _proposal(uid, "start_chat", text="once")
    no_runs(monkeypatch)
    with monkeypatch.context() as patch:
        patch.setattr(chat_run_state, "start_turn", Mock(side_effect=RuntimeError("busy")))
        assert not run_async(assistant_actions.confirm(uid, card))[1]["ok"]
    assert run_async(assistant_actions.confirm(uid, card))[1]["ok"]
    [created] = db.fetchall("SELECT id FROM chat_threads WHERE user_id=? AND kind='chat'", (uid,))
    assert len(user_texts(created["id"])) == 1
