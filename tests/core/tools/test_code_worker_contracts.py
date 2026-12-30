"""Worker contracts through the REPL with a recording runner and in-memory files."""
import json

import pytest

from tests.core.tools.test_code_mode import Runner, run_code, value_of
from tests.core.tools.test_code_mode_edges import Files
from tests.core.tools.test_code_mode_repl import command_answer, runs


@pytest.mark.parametrize("first, second", [
    ("sh('false')", "run_terminal_command('next')"),
    ("sh`false`", "write_file('held', 'x')"),
    ("$`false`", "write_file('held', 'x')"),
    ("$`false`", "sh('next')"),
])
def test_a_deferred_command_gates_the_change_sent_beside_it(first, second):
    runner = Runner(command_answer(1, "failed"))
    text, trace = run_code(f"""
const results = await Promise.allSettled([{first}, {second}]);
await write_file('retry', 'x');
return results.map(r => r.reason?.message);""", runner)
    assert trace["status"] == "done", text
    failed, held = json.loads(value_of(text))
    assert failed.startswith("sh false: exited 1")
    assert held.startswith("Not run: run_terminal_command false exited 1")
    assert runner.calls == [("run_terminal_command", {"command": "false"}),
                            ("write_file", {"path": "retry", "content": "x"})]


def test_mixed_changes_keep_their_order_and_options_without_starting_unused_dollars():
    runner = Runner(command_answer(1, "probe"))
    text, trace = run_code("""
const unused = $`unused`;
await Promise.all([write_file('first', 'x'), $`second`.nothrow(), sh`third`.cwd('here').nothrow(),
                   sh('fourth').timeout(1234).nothrow(), $`fifth`.nothrow().text(), write_file('last', 'x')]);
return 'done';""", runner)
    assert trace["status"] == "done" and "never awaited and did not run (1):\n- unused" in text, text
    assert [args for _, args in runner.calls] == [
        {"path": "first", "content": "x"}, {"command": "second"}, {"command": "third", "cwd": "here"},
        {"command": "fourth", "timeout": 1234}, {"command": "fifth"}, {"path": "last", "content": "x"},
    ]


@pytest.mark.parametrize("command", ["sh('check')", "sh`check`", "$`check`"])
def test_saved_shell_helpers_keep_the_invoking_run_across_deferred_start(command):
    runner = Runner(command_answer(0, "checked"))
    out = runs(f"const check = () => {command}.cwd('app'); 1", "await null; await check()",
               "await Promise.all([check()])", runner=runner)
    assert out[1] == "checked" and json.loads(out[2]) == ["checked"], out
    assert runner.calls == [("run_terminal_command", {"command": "check", "cwd": "app"})] * 2


def test_a_lazy_shell_first_awaited_after_another_call_runs_once_in_its_own_turn():
    runner = Runner(command_answer(0, "checked"))
    out = runs("const later = $`later`; await write_file('first', 'x'); await later; await later", runner=runner)
    assert out == ["checked"]
    assert runner.calls == [("write_file", {"path": "first", "content": "x"}),
                            ("run_terminal_command", {"command": "later"})]


def test_resuming_abandoned_shell_work_does_not_borrow_the_new_runs_owner():
    runner = Runner(command_answer(0))
    out = runs("""
const resume = new Promise(resolve => { globalThis.release = resolve });
const deferred = $`unused`;
const abandoned = (async () => {
  await resume;
  const results = await Promise.allSettled([sh('old'), sh`old`, deferred]);
  return results.map(r => r.reason?.message);
})();
'left'""", "release(); await abandoned", runner=runner)
    assert runner.calls == []
    errors = json.loads(out[1])
    assert len(errors) == 3 and all(e.startswith("Stopped: the run_code call that made it has ended") for e in errors)


@pytest.mark.parametrize("start, end, text, expected", [
    (2, 2, "B\nC", "a\r\nB\r\nC"),
    (3, 2, "c", "a\r\nb\r\nc"),
    (2, 1, "middle", "a\r\nmiddle\r\nb"),
    (2, 2, "", "a"),
    (1, 2, "", ""),
])
def test_replace_lines_preserves_unterminated_crlf_files(start, end, text, expected):
    files = Files(win="a\r\nb")
    out, trace = run_code(f"await replaceLines('win', {start}, {end}, {json.dumps(text)})", files)
    assert trace["status"] == "done", out
    assert files.files["win"] == expected


@pytest.mark.parametrize('body, expected', [('A\n\nB', 'A\n\n'), ('\nB', '\n'), ('A\r\n\r\nB', 'A\r\n\r\n'),
                                             ('A\r\n\nB', 'A\r\n\n')])
def test_deletion_at_unterminated_eof_keeps_the_blank_line_above(body, expected):
    files = Files(sample=body)
    last = body.count('\n') + 1
    out, trace = run_code(f"await replaceLines('sample', {last}, {last}, '')", files)
    assert trace['status'] == 'done', out
    assert files.files['sample'] == expected


def test_shell_comments_cannot_turn_failure_into_no_match():
    from app import code_mode

    for command, benign in [('false # | test 1', False), ('false \\\n# | test 1', False),
                            ('false $(echo | test 1)', False), ('grep x f # note | false', True),
                            ('grep x # note\nfalse', False), ('grep a#b | false', False),
                            ('grep "#" | false', False), (r'grep \# | false', False)]:
        assert code_mode.no_match(command, 1) is benign, command
        cmd = json.dumps(command)
        got = runs(f"(await Promise.allSettled([sh({cmd}), $({cmd})])).map(r => r.status)",
                   runner=Runner(command_answer(1)))
        assert json.loads(got[0]) == ['fulfilled' if benign else 'rejected'] * 2, command


def test_a_semicolonless_declaration_does_not_absorb_the_next_statement():
    assert runs("let x\n[1,2].forEach(n=>x=n);x", "x") == ["2", "2"]


def test_settlement_snapshots_getters_before_rendering_and_awaits_only_two_levels():
    out = runs("""
let count = 0;
({get text() { return 'line\\n' + ++count }, nested: {get value() { return ++count }},
  array: [Promise.resolve(3)], deep: {more: {get value() { ++count; return Promise.resolve(4) }}}})""", "count")
    assert out[0] == ('--- text ---\nline\n1\nnested: {"value":2}\narray: [3]\n'
                      'deep: {"more":{"value":"[object Promise]"}}')
    assert out[1] == "3"


def test_a_simple_getter_and_an_array_getter_are_each_read_once():
    out = runs("let count = 0; ({get n() { return ++count }})",
               "const a = []; Object.defineProperty(a, 0, {get() { return Promise.resolve(++count) }}); a", "count")
    assert json.loads(out[0]) == {"n": 1}
    assert json.loads(out[1]) == [2] and out[2] == "2"


@pytest.mark.parametrize("call_expr", ["sh('echo x')", "sh`echo x`", "(await $`echo x`).stdout"])
def test_saved_async_shell_helper_runs_after_await_in_later_run(call_expr):
    runner = Runner(command_answer(0, "x"))
    out = runs(
        f"const f = async () => {{ await read_file('a'); return await {call_expr}; }}; 1",
        "await f()",
        "await Promise.all([1, 2].map(() => f()))",
        runner=runner,
    )
    assert out[1] == "x" and json.loads(out[2]) == ["x", "x"], out
    assert [name for name, _ in runner.calls] == [
        "read_file", "run_terminal_command",
        "read_file", "read_file", "run_terminal_command", "run_terminal_command",
    ]


def test_unawaited_promise_in_tool_args_is_rejected_and_gates_same_host_siblings():
    runner = Runner(command_answer(0, "ok"))
    text, trace = run_code("""
const r = await Promise.allSettled([
  run_terminal_command({command: 'pwd', cwd: Promise.resolve('/tmp'), host: 'box'}),
  grep({pattern: 'x', path: Promise.resolve('src')}),
  sh(Promise.resolve('echo hi'), {host: 'box'}),
  write('a.txt', read_file('b.txt'), {host: 'box'}),
  write_file({path: 'held.txt', content: 'x', host: 'box'}),
  write_file({path: 'other.txt', content: 'x', host: 'elsewhere'}),
]);
return r.map((x) => x.reason?.message || 'ran');""", runner)
    assert trace["status"] == "done", text
    msgs = json.loads(value_of(text))
    assert "run_terminal_command: cwd is an unawaited Promise" in msgs[0]
    assert "grep: path is an unawaited Promise" in msgs[1]
    assert "run_terminal_command: command is an unawaited Promise" in msgs[2]
    assert "write_file: content is an unawaited Promise" in msgs[3]
    assert msgs[4].startswith("Not run: ")
    assert msgs[5] == "ran"
    assert [name for name, _ in runner.calls] == ["read_file", "write_file"]
    assert runner.calls[1] == ("write_file", {"path": "other.txt", "content": "x", "host": "elsewhere"})


def test_write_rejects_undefined_and_accepts_shell_output():
    runner = Runner(command_answer(0, "hi\n"))
    out = runs(
        "let x; await write('u.txt', x).catch((e) => e.message)",
        "await write('s.txt', await $`echo hi`)",
        runner=runner,
    )
    assert "needs content" in out[0]
    assert out[1] == "2"
    assert runner.calls == [
        ("run_terminal_command", {"command": "echo hi"}),
        ("write_file", {"path": "s.txt", "content": "hi"}),
    ]


def test_sigkill_ended_kind_is_killed_not_cpu():
    from app import code_mode

    assert code_mode._ended_kind("the system killed it (server out of memory, or its lifetime CPU limit)") == "killed"
    assert code_mode._ended_kind("it used its CPU limit") == "cpu"


def test_replace_lines_rejects_shifted_or_substring_concurrent_edits():
    for mutated in ("one\nnew\nold\n", "one\nold copy\n"):
        files = Files(sample="one\nold\n")
        orig_call = files.__call__

        async def racing(name, args):
            if name == "search_replace":
                files.files["sample"] = mutated
            return await orig_call(name, args)

        text, trace = run_code("await replaceLines('sample', 2, 2, 'fixed', {expect: 'old'})", racing)
        assert trace["status"] == "error" and "changed between its read and its edit" in text
        assert files.files["sample"] == mutated


def test_v8_repl_preserves_var_reassigned_fn_promise_aliases_maps_and_snapshots():
    # Finding 8: non-string Map keys serialize as entry pairs without dropping collisions.
    out = runs("new Map([[1, 'num'], ['1', 'str'], [{}, 'a'], [{}, 'b']])")
    assert json.loads(out[0]) == [[1, "num"], ["1", "str"], [{}, "a"], [{}, "b"]]

    # Finding 9 & 10: uninitialized var keeps its value; reassigned functions persist across snippets.
    out = runs(
        "var keep = 73; var keep; function f() { return 1; } const callF = () => f(); f = () => 2; [keep, f(), callF()]",
        "[keep, f(), callF()]",
        "const r = h(); function h() { return 5; } h = () => 9; [r, h()]",
        "h()",
    )
    assert json.loads(out[0]) == [73, 2, 2]
    assert json.loads(out[1]) == [73, 2, 2]
    assert json.loads(out[2]) == [5, 9]
    assert out[3] == "9"

    # Finding 11: saved promise aliases stay identical after isolation.
    out = runs("const p = Promise.resolve(42), q = p, box = {p}; 0", "[p === q, p === box.p, await p, await box.p]")
    assert json.loads(out[1]) == [True, True, 42, 42]

    # Finding 16 & 18: computed template indexing works; literal filenames in logs are untouched.
    text, trace = run_code("const text = 1; log('run-42/code.js:22'); return `abc`[text];", Runner())
    assert trace["status"] == "done" and value_of(text) == "b" and "run-42/code.js:22" in text

    # Finding 7: mutating a returned tool object does not alter recovered output.
    runner = Runner(command_answer(0, "real"))
    text, trace = run_code("const r = await run_terminal_command('true'); r.exit_code = 17; r.output = 'fake'; return;", runner)
    assert trace["status"] == "done"
    recovered = json.loads(value_of(text).split("\n", 1)[1])
    assert recovered["exit_code"] == 0 and recovered["output"] == "real"

    # Finding 15: slice(offset, 0) returns empty string without reading the file; negative rejects.
    runner = Runner()
    out = runs("await file('a.txt').slice(1, 0)", "await file('a.txt').slice(1, -1).catch((e) => e.message)", runner=runner)
    assert out[0] == "" and "non-negative" in out[1] and runner.calls == []

    # Finding 3 in worker: negated commands and find exit 1 throw instead of resolving as no-match.
    runner = Runner(command_answer(1, "err"))
    out = runs(
        "await sh('! test 2 -gt 1').catch((e) => e.message.split('\\n')[0])",
        "await sh('find missing -name x').catch((e) => e.message.split('\\n')[0])",
        runner=runner,
    )
    assert out[0] == "sh ! test 2 -gt 1: exited 1" and out[1] == "sh find missing -name x: exited 1"


def test_last_calls_bounds_object_payloads_and_lazily_keeps_unmutated_snapshot():
    payload = json.dumps({"notice": "x", "matches": [{"text": "z" * 4000}]})

    def answer(name, args):
        if name == "search_chats":
            return payload, {"name": name, "status": "done"}
        return "ok", {"name": name, "status": "done"}

    # Mutating a returned object before throwing still keeps the original snapshot in lastCalls.
    runner = Runner(answer)
    out = runs(
        "const r = await search_chats({query: 'z'}); r.matches = []; throw new Error('boom');",
        "return [lastCalls.length, lastCalls[0].value.matches[0].text.length];",
        runner=runner,
    )
    assert "boom" in out[0] and json.loads(out[1].split("\n", 1)[1]) == [1, 4000]


