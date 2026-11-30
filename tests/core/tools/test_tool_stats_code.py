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
