"""run_code: what a snippet names and chains. sh takes $'s chained options and
still resolves to text, nothrow lets the commands beside it run, code that
ends in a declaration returns it, a name taken for held gets the names the
REPL does hold, and the counts beside a run (calls, reuse, long paths).

The real V8 worker runs the code; calls come back to recording fakes.
"""
import json

import pytest

from app import code_mode, tool_stats
from tests.core.tools.test_code_mode import Runner, run_code, value_of
from tests.core.tools.test_code_mode_repl import command_answer, runs


def test_sh_takes_chained_options_and_still_resolves_to_its_text():
    runner = Runner(command_answer(1, "a\nb\n"))

    out = runs('const t = await sh("make").cwd("app").timeout(9000).nothrow();\n[typeof t, t]',
               'await sh("ls", {cwd: "x"}).lines()',
               'await sh`make ${"all"}`.cwd("web").nothrow()',
               '(await sh("make", {nothrow: true})).split("\\n").length', runner=runner)

    assert json.loads(out[0]) == ["string", "a\nb\n\n[exit 1]"]
    assert "sh ls: exited 1" in out[1]
    assert out[2] == "a\nb\n\n[exit 1]" and out[3] == "4"
    assert runner.calls[0] == ("run_terminal_command", {"command": "make", "cwd": "app", "timeout": 9000})
    assert runner.calls[2] == ("run_terminal_command", {"cwd": "web", "command": "make 'all'"})


def test_sh_tagged_nothrow_omits_exit_marker_for_no_match():
    runner = Runner(command_answer(1, ""))
    out = runs('await sh`grep nope a.txt`.nothrow()', 'await sh("grep nope a.txt").nothrow()', runner=runner)
    assert out == ["", ""]


def test_a_command_sent_with_nothrow_does_not_stop_the_changes_beside_it():
    def answer(name, args):
        return command_answer(1 if "probe" in str(args.get("command")) else 0, "out")(name, args)

    runner = Runner(answer)
    text, trace = run_code("""
const r = await Promise.allSettled([$`probe a`.nothrow(), sh("probe b", {nothrow: true}),
  run_terminal_command({command: "probe c", nothrow: true}), write_file("c.txt", "x")]);
return r.map((x) => x.status);""", runner)

    assert trace["status"] == "done", text
    assert json.loads(value_of(text)) == ["fulfilled"] * 4
    # nothrow is the code's word, not the tool's: it never reaches the call.
    assert sorted(args.get("command") or args["path"] for _, args in runner.calls) == ["c.txt", "probe a", "probe b", "probe c"]
    assert all("nothrow" not in args for _, args in runner.calls)


def test_a_dollar_command_can_start_in_the_background():
    runner = Runner(command_answer(0))
    runs("await $`make watch`.background()", runner=runner)
    assert runner.calls == [("run_terminal_command", {"command": "make watch", "background": True})]


def test_code_that_ends_in_a_declaration_returns_it_unless_it_logged():
    out = runs("const n = 20 + 22;", "const m = n + 1;\nlog('shown');", "const [a, b] = [1, 2];")
    assert out[0] == "42" and "shown" in out[1] and "43" not in out[1]
    assert out[2].startswith("(no value")


def test_a_name_taken_for_held_gets_the_names_the_repl_holds():
    out = runs("const APP = 'services/checkout';\nAPP", "await read_file(ROOT + '/a.py')")
    assert "ROOT is not defined in this chat's REPL: it holds APP (string)" in out[1]
    assert "Define ROOT in this snippet" in out[1] and "backtick" not in out[1]

    text, _ = run_code("return plan.indexOf('x');", Runner())
    assert "it holds no names from earlier snippets" in text


@pytest.mark.parametrize("code, hint", [
    ("print('x');", "Use log(...)"),
    ("return btoa('x');", "base64 is not built in"),
    ("const body = {stream: False};\nreturn 1;", "That is Python"),
    ("const r = await sh('sed -n '1,3p' a.txt');\nreturn r;", "write it as $`…`"),
    ("const s = r'''\nx\n''';", "That line is Python"),
    ("return await file('a.py').then((x) => x);", "file(path) is not a promise"),
    ("return await read_file('a').nothrow();", "Only $`…` and sh(…) take .nothrow()"),
    ("return await get_command_output({id: 'j1'});", "get_command_output is a tool of its own: call it directly"),
])
def test_a_slip_from_another_language_or_helper_gets_its_own_fix(code, hint):
    text, _ = run_code(code, Runner())
    assert hint in text and "Each helper is async" not in text


def test_a_run_counts_its_calls_and_a_name_an_earlier_run_left(monkeypatch):
    noted = []
    monkeypatch.setattr(tool_stats, "note", lambda name, kind, **kw: noted.append(kind))
    runner = Runner()

    runs("const APP = 'services/checkout';\nconst hits = (s) => s.length;\nawait read_file(APP + '/a.py');",
         "const [a, b] = await Promise.all([read_file(APP + '/a.py'), read_file(APP + '/b.py')]);\nhits(a + b)",
         "const f = (APP) => APP;\nlog('only logged');", runner=runner)

    first, second, third = (noted[:noted.index("calls_2_4")], noted[noted.index("calls_2_4"):noted.index("no_calls")],
                            noted[noted.index("no_calls"):])
    assert "calls_1" in first and "reuse" not in first
    assert "reuse" in second
    # A parameter of its own name is no reuse, and a run that logged gave a value.
    assert "reuse" not in third and "no_value" not in noted


def test_a_long_folder_written_out_three_times_is_a_long_literal():
    path = "/srv/shop/services/checkout-api/src/handlers"
    assert code_mode.long_literal("\n".join(f'await read_file("{path}/{name}.js");' for name in "abc"))
    assert not code_mode.long_literal(f'const DIR = "{path}";\nawait read_file(DIR + "/a.js");')
    assert not code_mode.long_literal('await read_file("src/a.js"); await read_file("src/b.js"); await read_file("src/c.js");')
