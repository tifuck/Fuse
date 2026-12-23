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
