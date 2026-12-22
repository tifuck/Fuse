"""Assistant subagent tools: fake chat store and live follow-up queue only."""
import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from app import assistant, assistant_agents as agents, assistant_management, chat_children, db, secret_guard
from app.assistant_management import ActionError

CHAT = {"chat": "public-chat"}
AGENT = {**CHAT, "agent": "nested-run"}
SEND = {**AGENT, "text": "  Check the fixtures.  "}


@pytest.fixture
def store(monkeypatch):
    chat = dict(id=123, public_id=CHAT["chat"], title="Build", kind="project", archived=0, project_id=456, revision=1)
    child = dict(id=AGENT["agent"], root_run_id="root-run", parent_run_id="parent-run", agent_depth=2,
                 description="Check tests", status="running", cancel_requested=0, generation=None,
                 message="{}", message_delta=None, prompt="Inspect the suite.")
    state = SimpleNamespace(chat=chat, child=child, rows=[child], queued=[], accepted=True, masks=secret_guard.SecretMap([]),
                            settings={"level": "off", "projects": {"456": "suggest"}})

    def native(sql, params):
        assert "provider_messages" not in sql and "frozen_prompt" not in sql
        assert "p.user_id=%s AND p.thread_id=%s" in sql and "l.id=l.root_run_id" in sql
        assert "l.parent_run_id IS NULL" in sql and "c.parent_run_id IS NOT NULL" in sql
        uid, tid, project, value, owner, thread = params
        assert (uid, tid, project, owner, thread) == (7, 123, 456, 7, 123)
        if isinstance(value, int):
            assert "r.message" not in sql
            rows = state.rows[:value]
        else:
            rows = [row for row in state.rows if row["id"] == value]
        return SimpleNamespace(fetchall=lambda: rows)

    def queue(run_id, text, *, from_user=False, expected=None):
        assert expected == (7, 123, "parent-run", "root-run", None)
        state.queued.append((run_id, text, from_user))
        return state.accepted

    monkeypatch.setattr(db, "fetchone", lambda sql, params: chat if params == (7, CHAT["chat"]) else None)
    monkeypatch.setattr(db, "tx", lambda: nullcontext(SimpleNamespace(native=native)))
    monkeypatch.setattr(assistant_management, "project", lambda uid, pid, start: {"target": "endpoint"})
    monkeypatch.setattr(assistant, "profile", lambda uid: {"name": "Juniper", "settings": state.settings})
    monkeypatch.setattr(chat_children, "queue_followup", queue)
    monkeypatch.setattr(secret_guard, "map_for", lambda uid: state.masks)
    return state


def test_list_keeps_nested_links_and_bounds_metadata(store):
    store.rows.extend({**store.child, "id": f"older-{i}"} for i in range(60))
    result = agents.list_agents(7, store.settings, CHAT)
    assert result["limited"] and len(result["agents"]) == 40
    assert result["agents"][0] == {"agent": "nested-run", "depth": 2, "parent": "parent-run",
                                   "status": "running", "description": "Check tests"}


def test_read_keeps_only_visible_text_and_separates_report(store):
    store.child.update(status="completed", message=json.dumps({
        "segments": [{"type": "content", "text": "Checking."}, {"type": "reasoning", "text": "private"},
                     {"type": "tool", "text": "private"}, {"type": "delivery", "text": "private"},
                     {"type": "content", "text": "Passed."}],
        "tools": [{"output": "private"}], "reasoning": "private"}))
    result = agents.read_agent(7, store.settings, AGENT)
    assert result["history"] == [{"role": "user", "text": "Inspect the suite."},
                                 {"role": "assistant", "text": "Checking."}]
    assert result["report"] == "Passed." and "private" not in json.dumps(result)


def test_only_completed_reports_are_returned_and_they_are_clipped(store):
    store.child.update(status="failed", message=json.dumps({"content": "a " * 2500, "error": "private"}))
    failed = agents.read_agent(7, store.settings, AGENT)
    assert not failed["report"] and "private" not in json.dumps(failed)
    store.child.update(status="completed", message=json.dumps({"content": "a " * 2500}))
    completed = agents.read_agent(7, store.settings, AGENT)
    assert len(completed["report"]) == 4000 and completed["report"].endswith("…")


def test_live_delta_is_bounded_and_server_notes_stay_hidden(store):
    store.child.update(prompt="[Fuse] private", message_delta=json.dumps([{}, {"segments": [
        {"type": "content", "text": str(i) + " x" * 2000} for i in range(8)]}]))
    result = agents.read_agent(7, store.settings, AGENT)
    assert not result["report"]
    assert [item["text"][0] for item in result["history"]] == list("4567")
    assert all(len(item["text"]) <= 800 for item in result["history"])


def test_subagent_text_is_masked_before_it_is_clipped(store):
    real, fake = "fictional-marmalade-value", "invented-standing-in-text"
    store.masks = secret_guard.SecretMap([secret_guard.Item(1, "sample", real, fake, True, 0, True, True)])
    token = "ghp_" + "a1B2" * 9

    def text(limit):
        return f"{real} " + "x " * ((limit - len(real) - 10) // 2) + token

    store.child.update(description=text(120), prompt=text(1200), status="completed", message=json.dumps({"segments": [
        {"type": "content", "text": text(800)}, {"type": "tool"}, {"type": "content", "text": text(4000)}]}))
    listed = json.dumps(agents.list_agents(7, store.settings, CHAT))
    store.child.update(description=text(120))
    read = agents.read_agent(7, store.settings, AGENT)
    assert len(read["history"]) == 2 and read["report"]
    for out in (listed, json.dumps(read)):
        assert fake in out and real not in out and "ghp_" not in out
    store.masks = secret_guard.SecretMap([], broken=True)
    for operation, args in ((agents.list_agents, CHAT), (agents.read_agent, AGENT)):
        with pytest.raises(ActionError, match="secret protection"):
            operation(7, store.settings, args)


@pytest.mark.parametrize("operation,args", [(agents.list_agents, CHAT), (agents.read_agent, AGENT),
                                             (agents.check_send, SEND)])
def test_owner_assistant_and_project_override_gates(store, operation, args):
    with pytest.raises(ActionError):
        operation(8, store.settings, args)
    with pytest.raises(ActionError):
        operation(7, {"level": "act", "projects": {"456": "see"}}, args)
    store.chat["kind"] = "assistant"
    with pytest.raises(ActionError):
        operation(7, store.settings, args)


@pytest.mark.parametrize("agent", [None, "", 1, "nested", "root-run", "other-chat-run"])
def test_agent_must_be_an_exact_child_of_this_chat(store, agent):
    with pytest.raises(ActionError):
        agents.read_agent(7, store.settings, {**AGENT, "agent": agent})
    with pytest.raises(ActionError):
        agents.check_send(7, store.settings, {**SEND, "agent": agent})


def test_recheck_and_relay_identifies_assistant_not_user(store):
    checked = agents.check_send(7, store.settings, SEND)
    assert checked["level"] == "suggest" and not store.queued
    assert agents.check_send(7, store.settings, checked["args"]) == checked
    receipt = asyncio.run(agents.send(7, checked["args"], "item"))
    assert store.queued == [("nested-run", "From Juniper, your assistant:\nCheck the fixtures.", False)]
    for ident in ("public-chat", "123", "456", "nested-run"):
        assert ident not in receipt and ident not in checked["summary"]


@pytest.mark.parametrize("change", [{"status": "completed"}, {"cancel_requested": 1},
                                    {"generation": "resumed"}, {"parent_run_id": "moved"}])
def test_send_rejects_stopped_or_reused_target(store, change):
    args = agents.check_send(7, store.settings, SEND)["args"]
    store.child.update(change)
    with pytest.raises(ActionError):
        asyncio.run(agents.send(7, args, "item"))
    assert not store.queued


def test_send_rechecks_project_reach(store):
    args = agents.check_send(7, store.settings, SEND)["args"]
    store.settings["projects"]["456"] = "read"
    with pytest.raises(ActionError):
        asyncio.run(agents.send(7, args, "item"))
    assert not store.queued


def test_queue_refusal_never_falls_back_to_continuation(store):
    store.accepted = False
    args = agents.check_send(7, store.settings, SEND)["args"]
    with pytest.raises(ActionError, match="stopped"):
        asyncio.run(agents.send(7, args, "item"))
    assert len(store.queued) == 1
