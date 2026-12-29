"""Fixes in run_code's worker JavaScript: values with keys JSON drops, "use strict"
and helper-named declarations at the top level, the value budget, quoted
search commands, file().exists(), write() byte counts, sh() without a
command, cut uncut values, and which run a call belongs to.

The real V8 worker runs the code; calls come back to recording fakes.
"""
import asyncio
import io
from types import SimpleNamespace
import json

from app import code_mode, code_worker
from tests.core.tools.test_code_mode import Runner, value_of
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


def test_only_changes_report_earlier_unanswered_changes(monkeypatch):
    messages, batch = [], asyncio.Event()
    on_call = code_mode._Run.on_call

    def record(self, msg):
        messages.append(msg)
        if len(messages) == 4:
            batch.set()
        on_call(self, msg)

    async def answer(name, args):
        await batch.wait()  # All four calls are outstanding together.
        if args["path"] == "fail":
            return "failed", {"status": "error"}
        return "ok", {"status": "done"}

    monkeypatch.setattr(code_mode._Run, "on_call", record)
    out = runs("""
const results = await Promise.allSettled([
  read_file('a'), write_file('fail', 'x'), read_file('b'), write_file('held', 'x')]);
await write_file('retry', 'x');
results[3].reason.message""", runner=answer)
    assert out[0].startswith("Not run: write_file fail failed")
    assert [m["pending"] for m in messages] == [[], [], [], [messages[1]["call"]], []]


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


def test_worker_writes_unicode_json(monkeypatch):
    buffer = io.BytesIO()
    monkeypatch.setattr(code_worker.sys, "stdout", SimpleNamespace(buffer=buffer))
    code_worker._write({"value": "café 🙂"})
    assert json.loads(buffer.getvalue()) == {"value": "café 🙂"}


def test_worker_joins_console_lines():
    assert code_worker._clip({"logs": ["one", "two"]})["logs"] == "one\ntwo"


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


def test_sh_accepts_tagged_template_and_nothrow():
    from tests.core.tools.test_code_mode import command_answer, run_code

    runner = Runner(lambda name, args: command_answer(1 if "fail" in str(args.get("command")) else 0, "ran")(name, args))
    text, trace = run_code("const x = 'hi there';\n({t: await sh`echo ${x}`, n: await sh('fail', {nothrow: true})})", runner)
    assert trace["status"] == "done", text
    assert runner.calls[0] == ("run_terminal_command", {"command": "echo 'hi there'"})
    assert runner.calls[1] == ("run_terminal_command", {"command": "fail"})
    assert "ran\n[exit 1]" in text


def test_bare_awaited_template_or_string_is_rejected():
    from tests.core.tools.test_code_mode import run_code

    for code, want in (("await `$ls -la`", "put $ before the backtick"),
                       ("await `ls -la`", "plain template string runs nothing"),
                       ("await 'ls -la'", "plain string runs nothing"),
                       ("`$ls -la`.catch((e) => e)", "put $ before the backtick")):
        runner = Runner()
        text, trace = run_code(code, runner)
        assert trace["status"] == "error" and want in text and runner.calls == [], (code, text)


def test_text_method_on_helper_string_gets_targeted_hint():
    from tests.core.tools.test_code_mode import run_code

    text, trace = run_code("const r = await read_file('a');\nr.text()", Runner())
    assert trace["status"] == "error" and "only file(path) and $`…` have .text()/.lines()/.json()" in text


def test_absolute_glob_pattern_error_names_path():
    import pytest
    from app.workspace import WorkspaceError, _confine_glob

    for pattern, win in (("/root/app/**/*.py", False), ("~/app/*.py", False), (r"C:\app\*.py", True)):
        with pytest.raises(WorkspaceError) as exc:
            _confine_glob(pattern, "/root/app", windows=win)
        msg = str(exc.value)
        assert "outside the project root" in msg and "pass the directory in `path`" in msg


def test_code_an_ended_run_left_going_cannot_call_as_the_next_run():
    # Audit D17: an unawaited loop of an ended run caught its Stopped error and kept calling; once the next
    # run started, its calls went through as that run's (its gate, taint scope, call cap and rows).
    first, second = Runner(), Runner()

    async def go():
        await code_mode.run(json.dumps({
            "code": "globalThis.errs = []; const go = new Promise((r) => { globalThis.open = r; });\n"
                    "(async () => { await go; for (let i = 0; i < 3; i++) { try { await read_file('left') } "
                    "catch (e) { errs.push(e.message) } } globalThis.over = true; })();\n'a'",
            "description": "Leave"}), call=first, kernel=("u", 1, ""))
        text, _ = await code_mode.run(json.dumps({
            "code": "open();\nwhile (!globalThis.over) await sleep(10);\nerrs.join('|')", "description": "Next"}),
            call=second, kernel=("u", 1, ""))
        return text

    errs = value_of(asyncio.run(go())).split("|")
    assert first.calls == [] and second.calls == []
    assert len(errs) == 3 and all(e.startswith("Stopped: the run_code call that made it has ended") for e in errs), errs


def test_a_function_an_earlier_run_defined_calls_as_the_run_that_calls_it():
    first, second = Runner(), Runner(command_answer(0, "listed"))

    async def go():
        await code_mode.run(json.dumps({
            "code": "async function ls() { return (await $`ls`).stdout }\n"
                    "function rd() { return read_file('x').then(() => grep('y')) }\n1",
            "description": "Define"}), call=first, kernel=("u", 1, ""))
        text, _ = await code_mode.run(json.dumps({"code": "const out = await ls();\nawait rd();\nout",
                                                  "description": "Use"}), call=second, kernel=("u", 1, ""))
        return text

    assert value_of(asyncio.run(go())) == "listed"
    assert first.calls == [] and [name for name, _ in second.calls] == ["run_terminal_command", "read_file", "grep"]


def test_code_cannot_end_another_run_or_take_the_helpers_of_a_later_one():
    assert runs("""
const names = Object.getOwnPropertyNames(globalThis).filter((n) => n.startsWith('__fuse'));
const prepare = Error.prepareStackTrace;
Error.prepareStackTrace = (e, sites) => sites.map((s) => s.getFunction()).filter((f) => f && !String(f).includes('names'));
const reached = new Error().stack.length;
Error.prepareStackTrace = prepare;
[names.length, reached].join()""", "1 + 1") == ["0,0", "2"]


def test_a_run_ends_with_its_value_after_the_code_replaced_what_the_worker_uses():
    out = runs("JSON.stringify = () => '5'; JSON.parse = () => 5; const Map = 5; [1]",
               "await read_file('a'); ({a: 2})", "Promise.prototype.then = () => 5; [3]", timeout=1000)
    assert [json.loads(value) for value in out] == [[1], {"a": 2}, [3]]


def test_shared_containers_are_scanned_once_per_run_without_reading_getters():
    out = runs("""
let visits = 0;
const rows = Array(10).fill(new Proxy([1, 2], {
  getOwnPropertyDescriptor(target, key) { visits++; return Reflect.getOwnPropertyDescriptor(target, key); }
}));
rows.push(rows);
const box = {get value() { visits++; }};
0""", "visits", "visits")
    assert out == ["0", "2", "4"]


def test_a_shallower_alias_reaches_nested_promises_and_each_slot_is_isolated():
    out = runs("""
const deep = {shared: {inner: {job: Promise.resolve(42)}}};
const shallow = deep.shared;
const other = shallow.inner.job;
const original = ((p) => () => p)(other);
0""", "[shallow.inner.job !== original(), other !== original(), await shallow.inner.job, await other]")
    assert json.loads(out[1]) == [True, True, 42, 42]


def test_an_ended_runs_code_stops_even_while_the_next_run_awaits_its_promise():
    first, second = Runner(), Runner()

    async def go():
        await code_mode.run(json.dumps({
            "code": "const gate = new Promise((r) => { globalThis.open = r; });\n"
                    "async function rd() { return await read_file('left') }\n"
                    "const left = async () => { await gate; return await rd().catch((e) => e.message) };\n"
                    "const job = left(), more = {list: [left()]};\n1",
            "description": "Leave"}), call=first, kernel=("u", 1, ""))
        text, _ = await code_mode.run(json.dumps({
            "code": "open();\nconst said = [await job, ...(await Promise.all(more.list))];\n"
                    "({said, own: await rd()})", "description": "Await"}), call=second, kernel=("u", 1, ""))
        return text

    out = json.loads(value_of(asyncio.run(go())))
    assert len(out["said"]) == 2 and all(e.startswith("Stopped: the run_code call that made it") for e in out["said"])
    assert out["own"] == "ok"
    assert first.calls == [] and second.calls == [("read_file", {"path": "left"})]


def test_the_names_an_outcome_lists_are_bounded():
    names = ["n" * 65, *(f"n{i}" for i in range(5000))]
    out = code_worker._clip({"ok": True, "kept": names, "used": names, "held": [[n, "undefined"] for n in names]})
    assert out["kept"] == out["used"] == [n for n, _ in out["held"]] == [f"n{i}" for i in range(code_worker.NAMES)]


def test_a_function_called_through_an_earlier_one_is_there_before_its_line():
    assert runs("function a() { return b() }\nconst v = a();\nfunction b() { return 42 }\nv") == ["42"]
    # Not the b an earlier run left; and the run's own b is what stays.
    assert runs("function b() { return 'old' }\n1",
                "function a() { return b() }\nconst v = a();\nfunction b() { return 'new' }\nv", "b()") == ["1", "new", "new"]


def test_functions_are_hoisted_through_chains_defaults_recursion_and_helper_names():
    assert runs("const v = c();\nfunction a() { return 1 }\nfunction b(x = a()) { return x + 1 }\n"
                "function c() { return b() }\nv") == ["2"]
    assert runs("function even(n) { return n ? odd(n - 1) : true }\nconst v = even(3);\n"
                "function odd(n) { return n ? even(n - 1) : false }\nv", "[even(4), odd(4)].join()") == ["false", "true,false"]
    assert runs("function grep() { return b() }\nconst v = grep();\nfunction b() { return 7 }\nv", "b()") == ["7", "7"]


def test_a_function_only_later_code_calls_can_be_replaced_by_a_later_run():
    assert runs("function a() { return b() }\nfunction b() { return 1 }\nfunction f(n) { return n ? f(n - 1) : 0 }\na()",
                "function b() { return 2 }\na()", "function f() { return 3 }\nf()") == ["1", "2", "3"]


def test_a_name_bound_inside_code_does_not_hoist_the_function_of_that_name():
    assert runs("const v = a([{id: 1}]);\nfunction a(l) { return l.map(b => b.id)[0] }\nfunction c() { return b() }\n"
                "function b() { return 1 }\nc()", "function b() { return 2 }\nc()") == ["1", "2"]
    for inner in ("[1].map(b => b)", "(function b() { return b })", "(() => { if (1) { var b = 1 } return b })()",
                  "(() => { try { throw 1 } catch (b) { return b } })()", "(() => { for (const b of [1]) b })()",
                  "(() => { let {x: b} = {}; return b })()", "(() => { switch (1) { case 1: let b = 1; b } })()",
                  "(() => { { function b() {} } return b })()", "class b { m() { return b } }"):
        out = runs(f"const v = [{inner}];\nfunction c() {{ return b() }}\nfunction b() {{ return 1 }}\nc()",
                   "function b() { return 2 }\nc()")
        assert out == ["1", "2"], inner


def test_a_function_read_outside_the_scope_that_shadows_its_name_is_hoisted():
    for body in ("return l.map(b => b.id)[0] + b()", "{ let b = 1; b } return 1 + b()", "for (const b of l) b; return 1 + b()",
                 "try { throw 1 } catch (b) { b } return 1 + b()", "switch (b()) { case 2: let b } return 1 + b()"):
        out = runs(f"const v = a([{{id: 1}}]);\nfunction a(l) {{ {body} }}\nfunction b() {{ return 2 }}\nv")
        assert out == ["3"], body
    # A default sees the function, not the variable of that name in the body.
    assert runs("const v = a();\nfunction a(x = b()) { var b = 1; return x + b }\nfunction b() { return 2 }\nv") == ["3"]
