"""Tool stats from run_code and background jobs (app/tool_stats.py): helper
calls run_code refuses and the code's slips are counted per model, and so is
how a background command ended. The code runs in the real worker; its calls
reach a recording fake, and the job's runner is scripted."""
import asyncio
import json

from app import code_mode, tool_stats
from tests.core.helpers import quick_user, run_async
from tests.core.tools._support import ScriptedRunner, launch
from tests.core.tools.test_code_mode import Runner

MODEL = "stats-code-model"


def test_refused_helper_calls_and_the_codes_slips_are_counted(fresh_db):
    code = "try { await read_file({file: 'a.txt'}); } catch (e) {}\nconst p = read_file('a');\n'got ' + p"
    text, _ = asyncio.run(code_mode.run(json.dumps({"code": code, "description": "Count"}), call=Runner(), model=MODEL))
    assert "turned a promise into text" in text
    stats = tool_stats.summary(hours=1)
    [refused] = [i for i in stats["issues"] if i["status"] == "refused" and MODEL in i["models"]]
    # Which argument the model got wrong, not what it passed.
    assert (refused["tool"], refused["phase"], refused["kind"], refused["sig"]) == (
        "read_file", "code", "bad_args", "has no argument file")
    assert stats["notes"]["run_code.promise_text"]["by_model"][MODEL] == 1


def test_a_read_result_the_code_could_not_read_is_counted_as_not_found(fresh_db):
    code = "try { await read_result('r_missing'); } catch (e) {}\n1"
    asyncio.run(code_mode.run(json.dumps({"code": code, "description": "Read"}), call=Runner(), model=MODEL, owner=(1, 1)))
    [issue] = [i for i in tool_stats.summary(hours=1)["issues"] if i["tool"] == "read_result" and MODEL in i["models"]]
    assert (issue["phase"], issue["status"], issue["kind"]) == ("code", "error", "not_found")


def test_how_a_background_command_ended_is_counted_with_its_exit_and_program(fresh_db):
    uid = quick_user()

    async def body():
        runner = ScriptedRunner()
        rec = await launch(uid, runner, command="cd /srv/app && rg TODO src | tail -n 5")
        await runner.started.wait()
        runner.release(code=127)
        await asyncio.wait_for(asyncio.shield(rec["future"]), 5)

    run_async(body())
    stats = tool_stats.summary(hours=1)
    assert stats["jobs"]["run_terminal_command"]["exit"] >= 1
    assert any((i["phase"], i["status"], i["kind"], i["sig"]) == ("job", "exit", "127", "rg") for i in stats["issues"])


def test_an_uncaught_failed_call_is_counted_as_its_cascade_without_the_command(fresh_db):
    denied = "Permission denied by Jev (Auto mode automation), not by the user. Do not access /srv; continue without it."
    runner = Runner(lambda name, args: (denied, {"name": name, "status": "error", "kind": "permission_denied",
                                                 "error": denied}))
    code = "await run_terminal_command({command: 'curl -fsS https://bob:pw@example.com/a -o /srv/x'})"
    _, trace = asyncio.run(code_mode.run(json.dumps({"code": code, "description": "Fetch"}), call=runner, model=MODEL,
                                         stats={"mode": "code_only"}))
    assert (trace["kind"], trace["stats_kind"], trace["sig"]) == (
        "code_error", "call_failed", "run_terminal_command: permission_denied")
    tool_stats.record("run_code", trace, model=MODEL, mode="code_only")
    [issue] = [i for i in tool_stats.summary(hours=1)["issues"] if i["tool"] == "run_code" and MODEL in i["models"]]
    assert (issue["kind"], issue["likely_cause"], issue["modes"]) == ("call_failed", "cascade", {"code_only": 1})


def test_fence_unstarted_shell_and_unhandled_failure_are_noted_in_tool_stats(fresh_db):
    def answer(name, args):
        if args.get("path") == "missing":
            return "From host box:\nNo such file", {"name": name, "status": "error", "host": "box"}
        return "From host box:\nok", {"name": name, "status": "done", "host": "box"}

    code = "```js\nread_file('missing');\n$`echo hi`;\nawait read_file('a');\nawait read_file('b');\n1\n```"
    asyncio.run(code_mode.run(json.dumps({"code": code, "description": "Notes"}), call=Runner(answer), model=MODEL))
    notes = tool_stats.summary(hours=1)["notes"]
    for key in ("run_code.fence_stripped", "run_code.unstarted_shells", "run_code.unhandled_failed"):
        assert notes[key]["by_model"][MODEL] == 1, key
