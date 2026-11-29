"""Fixes in run_code's worker JavaScript: values with keys JSON drops, "use strict"
and helper-named declarations at the top level, the value budget, quoted
search commands, file().exists(), write() byte counts, sh() without a
command, cut uncut values, and which run a call belongs to.

The real V8 worker runs the code; calls come back to recording fakes.
"""
import asyncio
import json

from app import code_mode, code_worker
from tests.core.tools.test_code_mode import Runner
from tests.core.tools.test_code_mode_repl import Moves, command_answer, runs


def test_keys_json_drops_are_left_out_of_a_value_with_multiline_text():
    out = runs('({a: "line1\\nline2", b: undefined, c: () => 1, s: Symbol("x"), d: 2})')
    assert out[0] == "--- a ---\nline1\nline2\nd: 2"


def test_top_level_declarations_persist_under_use_strict():
    assert runs('"use strict";\nconst x = 1;\nx', "x + 1") == ["1", "2"]


def test_only_the_helper_named_binding_of_a_declaration_stays_local():
    out = runs('const file = "a.py", data = 1;\nfile', "[typeof file, data]")
    assert out[0] == "a.py" and json.loads(out[1]) == ["function", 1]


def test_a_value_with_many_keys_stays_within_the_budget():
    code = ('const v = {log: "line\\n".repeat(60000)};\n'
            'for (let i = 0; i < 1000; i++) v["k" + i] = "x".repeat(300);\nv')
    value = runs(code)[0]
    assert "--- log ---\nline\n" in value and len(value) <= code_mode.VALUE_CHARS + 500


def test_exit_1_from_a_quoted_search_is_no_match():
    runner = Runner(command_answer(1, "nothing"))
    out = runs("await sh(\"grep -E 'foo|bar' a.txt\")",
               "(await $`grep 'a;b' a.txt`).exitCode",
               "await sh('grep \"x\\\\\"|y\" a.txt')",
               "let m;\ntry { await sh(\"grep 'a' f && make\") } catch (e) { m = 'threw' }\nm",
               runner=runner)
    assert out == ["nothing", "1", "nothing", "threw"]


def test_exists_asks_the_parent_and_reads_no_file(monkeypatch):
    asked = []
    on_call = code_mode._Run.on_call

    def answer(self, msg):
        if msg.get("name") != "exists":
            return on_call(self, msg)
        args = json.loads(msg["args"])
        asked.append(args)
        self.reply(msg["call"], {"ok": False, "error": "boom"} if args["path"] == "bad"
                   else {"ok": True, "value": args["path"] == "here"})

    monkeypatch.setattr(code_mode._Run, "on_call", answer)
    runner = Runner()
    out = runs("[await file('here').exists(), await file('gone', {host: 'win'}).exists(), "
               "await file('bad').exists().catch((e) => e.message)]", runner=runner)
    assert json.loads(out[0]) == [True, False, "boom"]
    assert asked == [{"path": "here"}, {"path": "gone", "host": "win"}, {"path": "bad"}] and runner.calls == []


def test_write_counts_utf8_bytes_of_text_with_a_lone_surrogate():
    runner = Runner()
    assert runs("await write('a.txt', 'a\\ud800\u00e9')", runner=runner) == ["6"]
    assert runner.calls[0][0] == "write_file"


def test_sh_without_a_command_says_so():
    out = runs("const m = [];\nfor (const a of [null, undefined, {}]) { try { await sh(a) } catch (e) { m.push(e.message) } }\nm")
    assert [s.startswith("sh takes a command string") for s in json.loads(out[0])] == [True] * 3


def test_a_cut_uncut_value_is_marked():
    long = "y" * (code_worker.RESULT_CHARS + 1)
    assert code_worker._clip({"ok": True, "value": "x", "full": long})["full_cut"] is True
    assert "full_cut" not in code_worker._clip({"ok": True, "value": "x", "full": "y"})


def test_a_later_run_owns_its_calls_and_warnings_while_an_earlier_one_goes_on():
    # Over 1 s: the first run has to move to the background (its deadline is 1 s) and stay live.
    moves, runner = Moves(), Runner()

    async def go():
        first, _ = await code_mode.run(json.dumps({
            "code": "async function f() { await sleep(0); return await read_file('x') }\nawait sleep(1300);\n"
                    "String(Promise.resolve(1));\nglobalThis.coercedNow = true;\n'one'",
            "description": "Slow", "timeout": 1000}), call=Runner(), kernel=("u", 1, ""), background=moves.background)
        second, _ = await code_mode.run(json.dumps({
            "code": "const r = await f();\nwhile (!globalThis.coercedNow) await sleep(20);\nr", "description": "Call"}),
            call=runner, kernel=("u", 1, ""))
        return first, second, await moves.jobs["j1"]

    first, second, (result, ok) = asyncio.run(go())
    assert "moved to the background" in first
    assert runner.calls == [("read_file", {"path": "x"})] and moves.calls == []
    assert "promise into text" not in second and "promise into text" in result
