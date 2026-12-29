"""run_code audit fixes (2026-11-29): a command that printed nothing reads as
"", file().exists() is true for a picture, the prompt and schema name only what
code can call, and code-made searches get more results than a direct call.

Real worker and tools on the fake SSH host (tests.core.tools._support);
nothing runs on a real machine."""
import asyncio
import io
import json

from app import chat_prompts, code_mode, workspace
from tests.core.tools.test_code_mode import one_round, value_of


def test_a_command_that_printed_nothing_reads_as_empty_text(ssh_host):
    ssh_host.shell.on("make quiet", out="")
    code = ('const a = await sh("make quiet");\nconst b = (await $`make quiet`).stdout;\n'
            'const c = (await run_terminal_command("make quiet")).output;\nJSON.stringify([a, b, c])')
    text, _, _ = one_round(ssh_host, code)
    assert json.loads(value_of(text)) == ["", "", ""]


def _png() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(out, format="PNG")
    return out.getvalue()


def test_exists_is_true_for_a_picture_and_false_for_a_missing_one(ssh_host):
    ssh_host.fs.write(f"{ssh_host.root}/shot.png", _png())
    text, _, _ = one_round(ssh_host, 'JSON.stringify([await file("shot.png").exists(), await file("gone.png").exists()])')
    assert json.loads(value_of(text)) == [True, False]


BASE = dict(instructions="", profile="", thread_context="", coding=True, project_session=True, bound_label="box",
            loaded_tools=["read_file", "monitor", "get_command_output"])


def test_the_prompt_says_which_tools_code_can_call():
    only = chat_prompts.build_system_prompt(**BASE, tools=[], code_mode=True, code_only=True)
    mixed = chat_prompts.build_system_prompt(**BASE, tools=["web_search"], spawn_tools=True, code_mode=True)
    # monitor and get_command_output are no functions in run_code: called directly.
    assert "Loaded tools: monitor, get_command_output. Call them directly;" in only
    assert "or inside `run_code`" not in only and "or inside `run_code`" not in mixed
    assert "the file and shell ones also inside `run_code`" in mixed
    # A host list is a direct call's: in code, one call per host; a code-only agent has no direct call to list them in.
    assert "one call per host under `Promise.all`" in only and "host list" not in only
    assert "one run_terminal_command host list (one call per OS); in code, make one call per host" in mixed
    # A script handed to a shell or interpreter always asks (permissions._INTERPRETER_SHELL): said once.
    assert only.count("always needs approval: write the script to a file in `<tmp>`") == 1
    # The helpers it names are the ones this agent can use.
    assert "write_file, search_replace, run_terminal_command and copy_file are async functions" in only
    assert "run_terminal_command, copy_file, web_search, fetch_url, spawn_subagent and get_subagent_output are async functions" in mixed


def test_run_code_declares_web_and_subagent_helpers_only_where_they_work():
    for only in (False, True):
        def desc(**flags):
            return code_mode.schema_for(only, "main", **flags)["function"]["description"]

        full, bare, web = desc(), desc(web=False, spawn=False), desc(spawn=False)
        assert "spawn_subagent" in full and "web_search" in full
        assert "spawn_subagent" not in bare and "web_search" not in bare and "Also: ." not in bare
        assert "spawn_subagent" not in web and "fetch_url" not in bare
        if only:
            for description in (full, web, code_mode.schema_for(True, "plan")["function"]["description"]):
                assert "declare function web_search(a: {queries:" in description
                assert "declare function fetch_url(a: {url:" in description
        else:
            assert "web_search and fetch_url, as those tools" in web
    plan = code_mode.schema_for(False, "plan", web=False)["function"]["description"]
    assert "web_search" not in plan and "Also: file(path)" in plan


def test_code_gets_more_search_results_than_a_direct_call(ssh_host, monkeypatch):
    commands = []

    async def tool_exec(user_id, host_id, cmd, cwd, seconds):
        commands.append(cmd)
        out = "".join(f"a{i}.py:1:hit\n" for i in range(1500)) if " rg " in cmd or "grep" in cmd.split("rg --files")[0] \
            else "".join(f"a{i}.py\n" for i in range(1500))
        return {"exit": 0, "out": out, "err": "", "error": "", "timed_out": False}

    monkeypatch.setattr(workspace, "_tool_exec", tool_exec)
    # From code the default stays 50, and the note names the higher ceiling.
    text, _, _ = one_round(ssh_host, 'const g = await grep("hit");\nJSON.stringify([g.split("\\n").filter((l) => l.endsWith(":1:hit")).length, g.includes("up to 1000")])')
    assert json.loads(value_of(text)) == [50, True]

    def run(name, args, raw):
        text, _ = asyncio.run(workspace.execute(name, json.dumps(args), user_id=ssh_host.uid, bound_host_id=ssh_host.host_id,
                                                bound_cwd=ssh_host.root, raw=raw))
        return [line for line in text.splitlines() if line.endswith((":1:hit", ".py"))]

    assert len(run("grep", {"pattern": "hit", "max_matches": 1000}, False)) == 200
    assert len(run("grep", {"pattern": "hit", "max_matches": 1000}, True)) == 1000
    assert len(run("glob", {"pattern": "*.py"}, False)) == 400
    assert len(run("glob", {"pattern": "*.py"}, True)) == 1500
