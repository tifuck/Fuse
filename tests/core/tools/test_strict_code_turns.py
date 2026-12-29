"""Strict routing through the real worker and durable turns, with a scripted provider."""
import json

import pytest

from app import artifacts, chat_tools, chats, code_mode, context_compact, memory, schedules, skills
from tests.core.agents._support import coding_user, tool_names, tool_result
from tests.core.features.test_skills import install
from tests.core.helpers import fake_provider, run_async, run_turn, text_frames, tool_call_frames
from tests.core.runs._support import provider_messages
from tests.core.tools.test_code_mode import code_call, project_thread


@pytest.fixture(autouse=True)
def strict(monkeypatch):
    monkeypatch.setattr(code_mode.settings, "code_only_models", ".*")


def test_every_catalog_tool_has_a_helper_and_only_the_two_edit_exceptions_are_direct():
    from app import agent_catalog

    full = chat_tools.openai_tools(["web_search"], coding=True, allow_spawn=True, memory="full",
                                   extra=[*agent_catalog.WORKSPACE_NAMES, *agent_catalog.ARTIFACT_NAMES,
                                          "propose_skill", "propose_task"])
    names = {s["function"]["name"] for s in full}
    assert names - {"run_code"} == set(code_mode.HELPERS) - {"read_transcript"}
    assert code_mode.CODE_ONLY_DIRECT == {"run_code", "write_file", "search_replace"}
    assert set(code_mode.CODE_ONLY_HIDDEN) == (names | {"read_result", "read_transcript"}) - code_mode.CODE_ONLY_DIRECT


def test_switching_modes_does_not_reuse_the_previous_direct_tools(fresh_db):
    uid = coding_user()
    thread = chats.create_thread(uid, model="offline", tools=["code_mixed"])
    with fake_provider(*(text_frames("ok") for _ in range(4))) as provider:
        for mode in ("code_mixed", "code_only", "code_none", "code_only"):
            chats.update_thread(uid, thread["id"], tools=[mode])
            run_async(run_turn(uid, "check mode", thread=chats.get_thread(uid, thread["id"])))
    mixed, first, tools, last = map(tool_names, provider.bodies)
    assert {"monitor", "todo_write", "load_skill", "search_tools", "spawn_subagent"} <= tools
    assert mixed == tools | {"run_code"} and "run_code" not in tools
    assert first == last == {"run_code", "write_file", "search_replace"}


@pytest.mark.parametrize("mode", ["code_only", "code_mixed", "code_none"])
def test_one_batch_skill_load_has_one_trace_and_keeps_both_names_for_compaction(fresh_db, monkeypatch, tmp_path, mode):
    monkeypatch.setattr(code_mode.settings, "skills_directory", str(tmp_path / "skills"))
    uid = coding_user()
    install(uid, "first", body="First guidance.\n")
    install(uid, "second", body="Second guidance.\n")
    thread = chats.create_thread(uid, model="offline", tools=[mode])
    if mode == "code_none":
        step = tool_call_frames([("s", "load_skill", {"names": ["first", "second"], "name": None, "file": None})])
    else:
        step = code_call("const names = ['first','second']; await load_skill({names, name:null, file:null, host:null})", "s")
    with fake_provider(step, text_frames("done")) as provider:
        _, run = run_async(run_turn(uid, "use both skills", thread=thread))
    assert run["status"] == "completed"
    result = tool_result(provider.bodies[1], "s")
    assert "First guidance." in result and "Second guidance." in result
    assert "_fuse_loaded_skills" not in json.dumps(provider.bodies[1])
    rows = run["message"]["tools"]
    assert [r["name"] for r in rows] == (["load_skill"] if mode == "code_none" else ["run_code", "load_skill"])
    if mode != "code_none":
        assert rows[1]["parent"] == rows[0]["id"]
    assert context_compact.loaded_skills(provider_messages(run["id"])) == ["first", "second"]


def test_large_direct_file_edit_and_nested_artifact_use_the_same_source(ssh_host):
    h = ssh_host
    thread = project_thread(h)
    source = "# Before\n" + "`const a = `${value}`;` \\ ' \" café\n" * 1900
    calls = tool_call_frames([
        ("w", "write_file", {"path": "page.md", "content": source}),
        ("e", "search_replace", {"path": "page.md", "old_string": "# Before", "new_string": "# After"}),
        ("a", "run_code", {"description": "Publish the page", "code": "await create_artifact({title:'Page',path:'page.md'})"}),
    ])
    with fake_provider(calls, text_frames("done")):
        tid, run = run_async(run_turn(h.uid, "Publish my page", thread=thread))
    rows = run["message"]["tools"]
    assert [r["name"] for r in rows] == ["write_file", "search_replace", "run_code", "create_artifact"]
    assert all(r["status"] == "done" for r in rows)
    assert h.fs.text(f"{h.root}/page.md") == source.replace("# Before", "# After")
    [made] = artifacts.list_in_scope(h.uid, thread_id=tid)
    assert made["title"] == "Page" and rows[-1]["parent"] == rows[-2]["id"]


def test_todos_and_confirmation_cards_survive_a_discarded_return_value(fresh_db, tmp_path, monkeypatch):
    monkeypatch.setattr(code_mode.settings, "skills_directory", str(tmp_path / "skills"))
    uid = coding_user()
    thread = chats.create_thread(uid, model="offline", tools=["code_only"])
    step = code_call("""
await todo_write({todos:[{content:'Draft proposals',status:'completed'}]});
await propose_skill({name:'review-notes',description:'Review my notes.',body:'Read the notes.'});
await propose_task({name:'Notes',prompt:'Review notes',trigger:{kind:'daily',at:'09:00',timezone:'UTC'}});
return 1;""")
    with fake_provider(step, text_frames("Drafted.")):
        tid, run = run_async(run_turn(uid, "Draft a skill and a task for my notes", thread=thread))
    assert run["status"] == "completed"
    message = chats.get_thread(uid, tid)["messages"][-1]
    head, todo, skill, task = message["tools"]
    assert all(row["parent"] == head["id"] and row["status"] == "done" for row in (todo, skill, task))
    assert todo["todos"][0]["content"] == "Draft proposals"
    assert [(p["kind"], p["status"]) for p in message["permissions"]] == [("skill_save", "pending"), ("task_save", "pending")]
    assert schedules.list_schedules(uid) == [] and skills.load(uid, "review-notes") == "Unknown skill."


def test_watch_id_works_across_snippets_for_inspection_and_cancellation(ssh_host, monkeypatch):
    from app import workspace
    from tests.core.helpers import wait_until_async
    from tests.core.tools.test_monitor import FeedRunner, job

    runner = FeedRunner()
    monkeypatch.setattr(workspace, "_make_monitor_ssh_runner", lambda *args: runner)
    thread = project_thread(ssh_host)
    start = code_call("const watch = await monitor({command:'tail -f build.log',description:'Build status'}); watch.id", "start")
    stop = code_call("""
const state = await get_command_output({id:watch.id, timeout_ms:0});
await kill_command({id:watch.id});
return state.status;""", "stop")

    async def turn():
        with fake_provider(start, stop, text_frames("done")) as provider:
            _, run = await run_turn(ssh_host.uid, "Watch and then stop", thread=thread)
        assert run["status"] == "completed"
        _, monitor, _, wait, kill = run["message"]["tools"]
        ident = monitor["job_id"]
        assert ident == wait["job_id"] == kill["job_id"]
        assert ident in tool_result(provider.bodies[1], "start")
        assert "running" in tool_result(provider.bodies[2], "stop")
        await wait_until_async(lambda: job(ident)["status"] == "cancelled")
        assert runner.cancelled

    run_async(turn())


def test_nested_memory_obeys_turn_settings_and_real_store(fresh_db, monkeypatch):
    import asyncio
    from app import permissions
    from tests.core.helpers import wait_until_async

    monkeypatch.setattr(code_mode.settings, "memory_enabled", True)
    uid = coding_user()
    chats.set_user_context(uid, memory_mode="confirm")
    code = """
await remember({name:'time-zone',type:'user',scope:'global',description:'Local time',body:'Central European Time'});
const saved = await recall({names:['time-zone']});
await forget({name:'time-zone',scope:'global'});
return saved;"""
    for off in (False, True):
        thread = chats.create_thread(uid, model="offline", tools=["code_only"], memory_off=off)
        pk = chats.resolve_thread_pk(uid, thread["id"])

        async def _drive():
            task = asyncio.create_task(run_turn(uid, "Test saving, recalling and forgetting my time zone", thread=thread))
            if not off:
                for tool in ("remember", "forget"):
                    [ask] = await wait_until_async(lambda: permissions.pending_asks(uid, pk))
                    assert ask["perm_kind"] == "memory" and ask["tool"] == tool and ask["user_only"]
                    permissions.resolve(uid, pk, ask["id"], "allow")
            return await task

        with fake_provider(code_call(code), text_frames("ok")) as provider:
            _, run = run_async(_drive())
        result = tool_result(provider.bodies[1], "call-1")
        assert ("Central European Time" in result) == (not off)
        assert run["message"]["tools"][0]["status"] == ("error" if off else "done")
        assert memory.list_all(uid) == []


def test_read_transcript_toggle_works_in_code_only_and_stays_hidden_when_off(fresh_db, monkeypatch):
    from app import agent_catalog

    uid = coding_user()
    thread = chats.create_thread(
        uid, model="offline", tools=["code_only"],
        messages=[{"role": "user", "content": "earlier question"}, {"role": "assistant", "content": "earlier answer"}],
    )
    # Disabled by default: never offered, never discovered, refused in run_code.
    check_off = code_call("return [await search_tools({names:['read_transcript']}), await read_transcript({offset:1}).catch(e => e.message)];")
    with fake_provider(check_off, text_frames("ok")) as provider:
        run_async(run_turn(uid, "check transcript off", thread=thread))
    assert "read_transcript" not in provider.bodies[0]["tools"][0]["function"]["description"]
    off_result = tool_result(provider.bodies[1], "call-1")
    assert '"tools": []' in off_result and "not available" in off_result

    # Enabled: still hidden as a direct tool, but advertised, discoverable, and callable in run_code.
    monkeypatch.setattr(agent_catalog, "READ_TRANSCRIPT_ENABLED", True)
    direct = tool_call_frames([("d", "read_transcript", {"offset": 1})])
    nested = code_call("return [await search_tools({names:['read_transcript']}), await read_transcript({offset:1, limit:10})];", "n")
    with fake_provider(direct, nested, text_frames("done")) as provider:
        _, run = run_async(run_turn(uid, "check transcript on", thread=chats.get_thread(uid, thread["id"])))
    assert run["status"] == "completed"
    assert tool_names(provider.bodies[0]) == {"run_code", "write_file", "search_replace"}
    assert "declare function read_transcript(" in provider.bodies[0]["tools"][0]["function"]["description"]
    assert "call it inside run_code" in tool_result(provider.bodies[1], "d")
    on_result = tool_result(provider.bodies[2], "n")
    assert "read_transcript" in on_result and "earlier question" in on_result and "earlier answer" in on_result
