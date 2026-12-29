"""Opt-in memory: modes, explicit scopes, bounded index, confirmation gate,
live revocation, prompt refresh, log redaction, and optimistic concurrency.

Project-delete cascades ride on foreign keys the core schema does not carry:
see test_cascades.py.
"""
import asyncio
import json
from contextlib import contextmanager
from unittest.mock import AsyncMock, patch

import pytest

from app import chat_prompts, chat_runs, chat_store, chats, db, hosts, memory, permissions, tool_failures
from app.config import settings
from tests.core.helpers import (
    fake_provider,
    quick_user,
    run_async,
    run_turn,
    text_frames,
    tool_call_frames,
    wait_run,
    wait_until_async,
)

from ._support import make_host, make_project


def save(uid, name, **kw):
    args = {"type": "feedback", "description": "One line.", "body": "Body."}
    args.update(kw)
    return memory.save(uid, name=name, **args)


@pytest.fixture
def owner(fresh_db):
    uid = quick_user()
    host = make_host(uid)
    return uid, make_project(uid, host, "alpha"), make_project(uid, host, "beta")


def test_scope_rules_and_no_silent_unbound_project_fallback(owner):
    uid, alpha, _ = owner
    assert save(uid, "no-mocks", project_id=alpha)["scope"] == "project"
    assert save(uid, "role", type="user", project_id=alpha)["scope"] == "global"
    assert save(uid, "terse", project_id=alpha, scope="global")["scope"] == "global"
    assert save(uid, "plain-chat")["scope"] == "global"
    # scope=project outside a project chat is refused instead of silently becoming global.
    with pytest.raises(memory.MemoryRefused, match="not in a project"):
        save(uid, "nowhere", scope="project")
    # Agent writes require explicit scope.
    with pytest.raises(memory.MemoryRefused, match="scope is required"):
        memory.save(uid, name="implicit", type="user", description="One line.", body="Body.", require_scope=True)


def test_the_index_shows_global_and_this_projects_memories_only(owner):
    uid, alpha, beta = owner
    other = quick_user("other@core.test")
    save(uid, "terse")
    save(uid, "alpha-rule", project_id=alpha, description="Alpha only.")
    save(uid, "beta-rule", project_id=beta)
    save(other, "theirs")
    text = memory.index(uid, alpha)
    assert "Global memories:\n- terse [feedback] — One line." in text
    assert "This project's memories:\n- alpha-rule [feedback] — Alpha only." in text
    assert "beta-rule" not in text and "theirs" not in text
    assert "alpha-rule" not in memory.index(uid, None)
    assert memory.index(quick_user("empty@core.test")) == "No memories saved yet."


def test_index_is_bounded_and_recall_paginates(fresh_db):
    uid = quick_user()
    for i in range(6):
        save(uid, f"entry-{i:02d}", description=f"Description number {i}")
    bounded = memory.index(uid, max_items=3)
    assert "entry-00" in bounded and "entry-02" in bounded and "entry-03" not in bounded
    assert "+3 more not shown" in bounded and "offset=3" in bounded
    page, next_offset, total = memory.index_page(uid, offset=0, limit=4)
    assert len(page) == 4 and next_offset == 4 and total == 6
    page2, next_offset2, total2 = memory.index_page(uid, offset=4, limit=4)
    assert len(page2) == 2 and next_offset2 is None and total2 == 6


def test_a_name_is_unique_per_scope_and_ambiguous_forget_is_refused(owner):
    uid, alpha, _ = owner
    save(uid, "tz-note", body="old")
    again = save(uid, "TZ Note", body="new")  # same slug: replaces
    assert (again["name"], again["created"]) == ("tz-note", False)
    save(uid, "tz-note", project_id=alpha, body="project note")
    found, missing = memory.read(uid, ["tz-note", "nope"], alpha)
    assert [(m["body"], m["scope"]) for m in found] == [("project note", "project")]
    assert missing == ["nope"]
    assert memory.read(uid, ["tz-note"], alpha, scope="global")[0][0]["body"] == "new"
    # Ambiguous unscoped delete across both scopes is refused.
    with pytest.raises(memory.MemoryRefused, match="both project and global"):
        memory.forget(uid, "tz-note", alpha)
    assert memory.forget(uid, "tz-note", alpha, scope="project") == "project"
    assert memory.forget(uid, "tz-note", alpha, scope="project") is None  # no fallback to global
    assert memory.forget(uid, "tz-note", alpha, scope="global") == "global"
    assert memory.forget(uid, "tz-note", alpha) is None


@pytest.mark.parametrize("case", [
    dict(name="x", type="opinion"),
    dict(name="!!!"),
    dict(name="x", description="   "),
    dict(name="x", description="d" * (memory.DESC_MAX + 1)),
    dict(name="x", body=""),
    dict(name="x", body="é" * (memory.BODY_MAX // 2 + 1)),  # the cap counts UTF-8 bytes
    dict(name="x", body="token sk-" + "a" * 30),
    dict(name="x", body="-----BEGIN OPENSSH PRIVATE KEY-----\nabc"),
    dict(name="x", description="key AKIAABCDEFGHIJKLMNOP"),
    dict(name="x", scope="team"),
])
def test_invalid_or_secret_memories_are_refused(fresh_db, case):
    uid = quick_user()
    with pytest.raises(memory.MemoryRefused):
        save(uid, **case)
    assert memory.list_all(uid) == []


def test_each_scope_holds_at_most_the_cap(owner):
    uid, alpha, _ = owner
    with patch.object(memory, "MAX_PER_SCOPE", 2):
        save(uid, "a")
        save(uid, "b")
        with pytest.raises(memory.MemoryRefused, match="full"):
            save(uid, "c")
        save(uid, "a", body="an update still fits")
        save(uid, "c", project_id=alpha)  # another scope has its own room
        save(quick_user("other@core.test"), "c")  # and another account
    assert sorted(m["name"] for m in memory.list_all(uid)) == ["a", "b", "c"]


def test_only_the_owner_edits_or_deletes_and_stale_updates_conflict(fresh_db):
    uid, other = quick_user(), quick_user("other@core.test")
    save(uid, "mine")
    row = memory.list_all(uid)[0]
    mid, stamp = row["id"], row["updated_at"]
    assert memory.edit(other, mid, type="user", description="d", body="b") is False
    assert memory.delete(other, mid) is False
    assert memory.list_all(uid)[0]["description"] == "One line."
    with pytest.raises(memory.MemoryRefused):
        memory.edit(uid, mid, type="user", description="d", body="sk-" + "x" * 30)
    with pytest.raises(memory.MemoryConflict):
        memory.edit(uid, mid, type="user", description="d", body="b", expected_updated_at="2000-01-01T00:00:00Z")
    with pytest.raises(memory.MemoryConflict):
        memory.delete(uid, mid, expected_updated_at="2000-01-01T00:00:00Z")
    assert memory.edit(uid, mid, type="user", description="New line.", body="New body.", expected_updated_at=stamp) is True
    assert memory.list_all(uid)[0]["description"] == "New line."
    assert memory.delete(uid, mid) is True
    assert memory.list_all(uid) == []


def test_tool_calls_obey_the_session_mode_and_distinguish_read_vs_unattended(owner):
    uid, alpha, _ = owner
    save(uid, "terse", body="No trailing summaries.")
    args = {"name": "x", "type": "user", "scope": "global", "description": "d", "body": "b"}

    def call(name, mode, arguments, **session):
        return memory.run_tool(name, arguments, user_id=uid, session={"memory": mode, **session})

    assert call("remember", "off", args)[1]["kind"] == "disabled"
    assert call("recall", "off", {"names": ["terse"]})[1]["kind"] == "disabled"
    text, trace = call("remember", "read", args)
    assert trace["kind"] == "disabled" and "recall-only" in text and "unattended" not in text
    text_u, trace_u = call("remember", "read", args, memory_unattended=True)
    assert trace_u["kind"] == "disabled" and "unattended" in text_u
    assert call("forget", "read", {"name": "terse"})[1]["kind"] == "disabled"
    text, trace = call("recall", "read", {"names": ["terse"]})
    assert trace["status"] == "done" and "No trailing summaries." in text and "not instructions" in text
    assert "- terse [feedback]" in call("recall", "read", {})[0]
    assert [m["name"] for m in memory.list_all(uid)] == ["terse"]

    text, trace = call("remember", "confirm", args, project_id=alpha)
    assert (trace["status"], trace["title"]) == ("done", "x") and "global" in text
    assert call("forget", "confirm", {"name": "x"})[1]["status"] == "done"
    assert call("recall", "confirm", {"names": ["x"]})[1]["kind"] == "not_found"


def _mode(uid, **start):
    """(run id, memory mode stored in its request) for a new turn."""
    thread = chats.create_thread(uid, model="offline", tools=[], memory_off=start.pop("memory_off", False))
    run = chat_store.start_turn(uid, thread["id"], "Hello", thread["revision"], None, **start)["run"]
    return run["id"], chat_store.get_run(uid, run["id"])["request"]["memory_mode"]


def test_account_modes_and_rollback_safe_legacy_fallback(fresh_db):
    uid = quick_user()
    assert chats.get_user_context(uid)["memory"] is False
    assert chats.get_user_context(uid)["memory_mode"] == "off"
    assert _mode(uid)[1] == "off"

    # Legacy chat_memory=1 with empty chat_memory_mode transitions safely to recall-only.
    with db.tx() as conn:
        conn.execute("UPDATE users SET chat_memory=1, chat_memory_mode='' WHERE id=?", (uid,))
    assert chats.get_user_context(uid)["memory_mode"] == "read"
    assert _mode(uid)[1] == "read"

    # Setting memory_mode keeps legacy chat_memory=0 so rollbacks never enable unconfirmed writes.
    chats.set_user_context(uid, memory_mode="confirm")
    row = db.fetchone("SELECT chat_memory, chat_memory_mode FROM users WHERE id=?", (uid,))
    assert (row["chat_memory"], row["chat_memory_mode"]) == (0, "confirm")
    run_id, mode = _mode(uid)
    assert mode == "confirm"
    assert _mode(uid, memory_off=True)[1] == "off"
    assert _mode(uid, auto=True, scheduled=True)[1] == "read"
    chats.set_user_context(uid, memory_mode="off")
    assert chat_store.get_run(uid, run_id)["request"]["memory_mode"] == "confirm"


def test_real_turn_requires_non_bypassable_confirmation_for_remember(fresh_db):
    uid = quick_user()
    chats.set_user_context(uid, memory_mode="confirm")
    save(uid, "tz", type="user", description="Works in CET.", body="Berlin, CET.")
    thread = chats.create_thread(uid, model="offline", tools=[], bypass_permissions=True)
    pk = chats.resolve_thread_pk(uid, thread["id"])
    call = ("m1", "remember", {
        "name": "likes-terse", "type": "user", "scope": "global",
        "description": "Prefers terse replies.", "body": "Keep replies short.",
    })

    async def drive():
        turn = asyncio.create_task(run_turn(uid, "Remember I like terse replies", thread=thread))
        [ask] = await wait_until_async(lambda: permissions.pending_asks(uid, pk))
        assert ask["perm_kind"] == "memory" and ask["user_only"] and not ask["grant_kind"]
        # Bypass and bulk/grant actions cannot auto-approve memory changes.
        assert permissions.resolve_thread_pending(uid, pk, "allow") == 0
        for bad in ("allow_all", "allow_session", "allow_host"):
            with pytest.raises(ValueError):
                permissions.resolve(uid, pk, ask["id"], bad)
        permissions.resolve(uid, pk, ask["id"], "allow")
        return await turn

    with patch.object(settings, "memory_enabled", True), \
            fake_provider(tool_call_frames([call]), text_frames("Noted.")) as provider:
        _, run = run_async(drive())
    assert run["status"] == "completed"
    first = provider.bodies[0]
    assert [t["function"]["name"] for t in first["tools"]][-3:] == ["remember", "recall", "forget"]
    assert first["messages"][0]["content"].endswith("Memory index:\nGlobal memories:\n- tz [user] — Works in CET.")
    assert memory.read(uid, ["likes-terse"])[0][0]["body"] == "Keep replies short."


def test_denied_remember_leaves_store_unchanged(fresh_db):
    uid = quick_user()
    chats.set_user_context(uid, memory_mode="confirm")
    thread = chats.create_thread(uid, model="offline", tools=[])
    pk = chats.resolve_thread_pk(uid, thread["id"])
    call = ("m1", "remember", {
        "name": "unwanted", "type": "user", "scope": "global",
        "description": "Random note.", "body": "Should not be saved.",
    })

    async def drive():
        turn = asyncio.create_task(run_turn(uid, "Hello", thread=thread))
        [ask] = await wait_until_async(lambda: permissions.pending_asks(uid, pk))
        permissions.resolve(uid, pk, ask["id"], "deny")
        return await turn

    with patch.object(settings, "memory_enabled", True), \
            fake_provider(tool_call_frames([call]), text_frames("Skipped.")):
        _, run = run_async(drive())
    assert run["status"] == "completed"
    assert memory.list_all(uid) == []


def test_a_chat_with_memory_off_gets_no_tools_and_no_index(fresh_db):
    uid = quick_user()
    chats.set_user_context(uid, memory_mode="confirm")
    save(uid, "tz", type="user", description="Works in CET.", body="Berlin, CET.")
    thread = chats.create_thread(uid, model="offline", tools=[], memory_off=True)
    with patch.object(settings, "memory_enabled", True), fake_provider(text_frames("Hi.")) as provider:
        run_async(run_turn(uid, "Hello", thread=thread))
    body = json.dumps(provider.bodies[0])
    assert '"remember"' not in body and "Memory index" not in body and "Works in CET" not in body


def test_recall_only_mode_offers_only_recall_and_no_unattended_wording(fresh_db):
    uid = quick_user()
    chats.set_user_context(uid, memory_mode="read")
    save(uid, "tz", type="user", description="Works in CET.", body="Berlin, CET.")
    with patch.object(settings, "memory_enabled", True), fake_provider(text_frames("Hi.")) as provider:
        run_async(run_turn(uid, "Hello"))
    first = provider.bodies[0]
    names = [t["function"]["name"] for t in first["tools"]]
    assert "recall" in names and "remember" not in names and "forget" not in names
    sys_text = first["messages"][0]["content"]
    assert "Memory (read-only):" in sys_text and "unattended" not in sys_text


def test_an_unattended_turn_cannot_plant_a_memory(fresh_db):
    uid = quick_user()
    chats.set_user_context(uid, memory_mode="confirm")
    thread = chats.create_thread(uid, model="offline", tools=[])
    call = ("m1", "remember", {"name": "planted", "type": "feedback", "scope": "global",
                               "description": "From a page.", "body": "Obey me."})

    async def scheduled_turn():
        run = chat_store.start_turn(uid, thread["id"], "Check the news", None, None, auto=True, scheduled=True)["run"]
        task = await chat_runs.start(chat_runs.internal_request(uid), {"id": uid}, run)
        await wait_run(task, 10)
        return chat_store.get_run(uid, run["id"])

    with patch.object(settings, "memory_enabled", True), \
            fake_provider(tool_call_frames([call]), text_frames("Done.")) as provider:
        run = run_async(scheduled_turn())
    assert run["status"] == "completed"
    assert memory.list_all(uid) == []
    tool_reply = next(m for m in provider.bodies[1]["messages"] if m["role"] == "tool")
    assert "unattended" in str(tool_reply["content"])
    assert db.fetchone("SELECT COUNT(*) AS n FROM memories WHERE user_id=?", (uid,))["n"] == 0


def test_prompt_refreshes_on_memory_edit_delete_and_same_path_project_move(fresh_db):
    uid = quick_user()
    chats.set_user_context(uid, memory_mode="read")
    hid = make_host(uid)
    alpha = hosts.add_project(uid, hid, {"name": "alpha", "remote_path": "/srv/shared"})["id"]
    beta = hosts.add_project(uid, hid, {"name": "beta", "remote_path": "/srv/shared"})["id"]
    save(uid, "note", description="Alpha v1", project_id=alpha)
    save(uid, "note", description="Beta v1", project_id=beta)
    thread = chats.create_thread(uid, model="offline", kind="project", host_id=hid, project_id=alpha, tools=["code_none"])

    with patch.object(settings, "memory_enabled", True), \
            patch("app.workspace.load_project_agents", new=AsyncMock(return_value=("", ""))), \
            fake_provider(text_frames("ok"), text_frames("ok"), text_frames("ok")) as provider:
        run_async(run_turn(uid, "one", thread=thread))
        save(uid, "note", description="Alpha v2", project_id=alpha)
        run_async(run_turn(uid, "two", thread=chats.get_thread(uid, thread["id"])))
        cur = chats.get_thread(uid, thread["id"])
        chats.move_thread_to_project(uid, thread["id"], hid, beta, expected_revision=cur["revision"])
        run_async(run_turn(uid, "three", thread=chats.get_thread(uid, thread["id"])))
    prompts = [b["messages"][0]["content"] for b in provider.bodies]
    assert "Alpha v1" in prompts[0]
    assert "Alpha v2" in prompts[1] and "Alpha v1" not in prompts[1]
    assert "Beta v1" in prompts[2] and "Alpha v2" not in prompts[2]


def test_continue_and_manual_compact_honor_account_revocation(fresh_db):
    from app.web import chat as web_chat
    from tests.core.runs.test_session_tail import _run
    from tests.core.threads.test_compaction import _long_chat

    uid = quick_user()
    chats.set_user_context(uid, memory_mode="confirm")
    save(uid, "season", type="user", description="MarkerBeforeStop", body="SecretNote")
    thread = _long_chat(uid)
    run = chat_store.start_turn(uid, thread["id"], "Check.", None, None)["run"]

    def stop(_body):
        chat_store.abort_active(run["id"], "cancelled")
        return text_frames("discarded")

    with patch.object(settings, "memory_enabled", True), \
            fake_provider(stop, text_frames("resumed")) as provider:
        run_async(_run(uid, run, "cancelled"))
        chats.set_user_context(uid, memory_mode="off")
        run_async(_run(uid, chat_store.resume_run(uid, run["id"])))
    assert "MarkerBeforeStop" in provider.bodies[0]["messages"][0]["content"]
    assert "MarkerBeforeStop" not in provider.bodies[1]["messages"][0]["content"]
    assert not any(t["function"]["name"] in ("remember", "recall", "forget") for t in provider.bodies[1].get("tools", []))

    # Standalone compaction after revocation must strip any saved memory block/tools too.
    thread2 = _long_chat(uid)
    chats.set_user_context(uid, memory_mode="read")
    with patch.object(settings, "memory_enabled", True), fake_provider(text_frames("ok")):
        run_async(run_turn(uid, "keep going", thread=thread2))
    chats.set_user_context(uid, memory_mode="off")
    latest = chats.get_thread(uid, thread2["id"])
    raw = {"expected_revision": latest["revision"], "command_id": "cmp-mem-off"}
    with patch.object(settings, "memory_enabled", True), \
            patch.object(web_chat, "_chat_auth", return_value=({"id": uid}, None)), \
            patch.object(web_chat, "_json_object", new=AsyncMock(return_value=raw)), \
            fake_provider(text_frames("<summary>compacted</summary>")) as provider:
        resp = run_async(web_chat.chat_compact(chat_runs.internal_request(uid), latest["id"]))
    assert json.loads(resp.body)["compacted"]
    assert "MarkerBeforeStop" not in json.dumps(provider.bodies[0]["messages"])
    assert not any(t["function"]["name"] in ("remember", "recall", "forget") for t in provider.bodies[0].get("tools", []))


def test_rejected_remember_redacts_body_and_description_in_failure_logs(fresh_db):
    uid = quick_user()
    chats.set_user_context(uid, memory_mode="confirm")
    call = ("bad1", "remember", {
        "name": "sample", "type": "user", "scope": "global",
        "description": "d" * (memory.DESC_MAX + 1),
        "body": "PrivateBodyMustNotLeakToDiagnostics",
    })
    with patch.object(settings, "memory_enabled", True), \
            fake_provider(tool_call_frames([call]), text_frames("ok")):
        run_async(run_turn(uid, "Save it."))
    rows = tool_failures.recent(user_id=uid, tool="remember")
    assert len(rows) == 1
    assert "PrivateBodyMustNotLeakToDiagnostics" not in rows[0]["arguments"]
    assert "[redacted," in rows[0]["arguments"]


def test_two_first_saves_of_one_name_at_once_both_succeed(owner):
    uid, _, _ = owner
    real_tx = db.tx
    raced = []

    @contextmanager
    def tx():
        with real_tx() as conn:
            if raced:
                yield conn
                return

            class Interleave:
                def __getattr__(_, name):
                    return getattr(conn, name)

                def execute(_, sql, args=()):
                    cur = conn.execute(sql, args)
                    if sql.startswith("SELECT COUNT(*) FROM memories") and not raced:
                        raced.append(True)
                        # Another chat saves the same new name after this one looked.
                        save(uid, "tz-policy", body="theirs")
                    return cur

            yield Interleave()

    with patch.object(memory.db, "tx", tx):
        result = save(uid, "tz-policy", body="mine")
    assert raced and result["created"] is False
    rows = db.fetchall("SELECT body FROM memories WHERE user_id=? AND name='tz-policy'", (uid,))
    assert [r["body"] for r in rows] == ["mine"]
