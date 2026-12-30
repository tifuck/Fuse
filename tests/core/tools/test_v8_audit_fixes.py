"""REPL regressions. In-process V8 with a JS recording fake, no worker or shell."""
import asyncio
import json

import pytest
from py_mini_racer import mini_racer

from app import code_mode as mode, code_worker as worker
from tests.core.tools.test_code_mode_fixes import FakeKernel, Recorder, msg, settle
from tests.core.tools.test_code_mode_repl import Moves


@pytest.fixture
def repl():
    with mini_racer() as ctx:
        ctx.eval(worker.ACORN.read_text(encoding="utf-8"))
        ctx.eval("""
        globalThis.calls = [];
        globalThis.__fuse_call = async (run, name, raw) => {
          const args = JSON.parse(raw);
          calls.push(args);
          const value = name === 'run_terminal_command'
            ? {status: 'done', exit_code: args.command.startsWith('grep') ? 1 : 0, output: args.command}
            : args.path === 'large' ? 'x'.repeat(300) : 'abc';
          return JSON.stringify({ok: true, value});
        };
        """)
        api = ctx.eval(worker.PRELUDE.replace(str(worker.LAST_CALLS_CHARS), '200'))
        number = 0

        def run(code, *, pending=False):
            nonlocal number
            number += 1
            made = json.loads(api['__fuse_transform'](json.dumps(code)))
            assert made['ok'], made
            script = ctx.eval(worker._script(made, code, number))
            promise = api['__fuse_run'](script, number, '{"win":"powershell"}', 5000, 5000)
            if pending:
                return promise
            return {**made, **json.loads(promise.get(timeout=5))}

        yield run


def test_redirect_errors_are_not_empty_searches(repl):
    for suffix, benign in [(' <missing', False), (' 1>out', False), (' <>file', False), (' >>file', False),
                           (' 2>&1', True), (' >&2', True), (' >/dev/null', True), (" 'a>b'", True)]:
        command = 'grep needle' + suffix
        assert mode.no_match(command, 1) is benign
        assert repl(f'await $({json.dumps(command)})')['ok'] is benign


@pytest.mark.parametrize('index', [999, 1000, 1_000_000_000])
def test_retained_array_slots_do_not_lend_the_next_run_to_old_work(repl, index):
    repl(f'''const a = [], gate = new Promise(r => globalThis.release = r);
             a[0] = a;
             a[{index}] = (async () => {{await gate; return await read_file('old').catch(e => e.message)}})();
             0''')
    result = repl(f'release(); [(await a[{index}]).startsWith("Stopped:"), calls.length]')
    assert json.loads(result['value']) == [True, 0]


def test_hoisting_and_saved_functions_share_one_binding(repl):
    repl('const first = rate(); function rate(){return 11} function quote(){return rate()}')
    assert json.loads(repl('function rate(){return 22} [rate(), quote()]')['value']) == [22, 22]
    assert json.loads(repl('const early = quote(); function rate(){return 33} [early, quote()]')['value']) == [33, 33]
    repl('function price(){return rate()}')
    assert repl('const v = price(); function rate(){return 44} v')['value'] == '44'


def test_hoisted_aliases_keep_names_duplicates_and_locations(repl):
    result = repl('''const __fn0 = 9; var f; const result = await f();
function f(){return 1}
async function f(){return g().next().value}
function* g(){yield __fn0}
[result, f.name, g.name]''')
    assert json.loads(result['value']) == [9, 'f', 'g']
    body = 'function x(){throw Error("bad")}'
    failure = repl('x();\n' + body)
    assert 'at x (' in failure['error'] and f"code.js:3:{body.index('Error') + 1}" in failure['error']


def test_call_labels_use_the_dispatched_arguments(repl):
    code = '''const a = {path:'one'}, first = read_file(a); a.path = 'two';
              await Promise.all([first, read_file(a)]);'''
    assert json.loads(repl(code + 'return;')['value']) == {'1_read_file_one': 'abc', '2_read_file_two': 'abc'}
    repl(code + 'throw Error("fail")')
    assert json.loads(repl('lastCalls.map(c => c.subject)')['value']) == ['one', 'two']
    repl('''let reads = 0; await read_file({toJSON(){return {get path(){reads++; return 'original'}}}});
            throw Error('fail')''')
    assert json.loads(repl('[lastCalls[0].subject, reads]')['value']) == ['original', 1]


def test_no_return_preserves_omissions_and_completion_numbers(repl):
    result = repl("for (const path of ['a','b','large','c']) await read_file(path); return;")
    assert result['dropped_calls'] == 1
    values = json.loads(result['value'])
    assert 'omitted' in values['3_read_file_large'] and values['4_read_file_c'] == 'abc'
    assert 'omitted' in repl("await read_file('large'); return;")['value']
    assert '2_read_file_small' in repl("await read_file('large'); await read_file('small'); return;")['value']


def test_custom_serializers_use_original_receiver_and_key_once(repl):
    result = repl('''let reads = 0, count = 0;
        const price = Object.defineProperty({toJSON(k) {return [k, this === price, this.cents / 100]}},
                                            'cents', {value:125});
        const hidden = Object.defineProperty({text:'x\\ny'}, 'toJSON', {
            get(){reads++; return function(){count++; return {value:Promise.resolve(42)}}}
        });
        const arr = [1]; arr.toJSON = () => 'array';
        ({price, hidden, arr})''')
    assert json.loads(result['value']) == {'price': ['price', True, 1.25], 'hidden': {'value': 42}, 'arr': 'array'}
    assert repl('[reads,count].join()')['value'] == '1,1'
    assert repl("({text:'x\\ny', toJSON() {return 7}})")['value'] == '7'
    result = repl('let n = 0; ({toJSON(){n++; return this}, x:Promise.resolve(8)})')
    assert json.loads(result['value']) == {'x': 8} and repl('n')['value'] == '1'
    result = repl('let seen = 0; ({get toJSON(){seen++; return function(){return this}}, x:7})')
    assert json.loads(result['value']) == {'x': 7} and repl('seen')['value'] == '1'


def test_preview_does_not_split_surrogates(repl):
    result = repl("[0, 1, 2, 2.9, 3, Infinity].map(n => preview('a𝄞b', n).split(' …')[0])")
    assert json.loads(result['value']) == ['', 'a', 'a', 'a', 'a𝄞', 'a𝄞b']


def test_fractional_slice_is_floored_before_reading(repl):
    result = repl("[await file('a').slice(1, .5), await file('a').slice(1, 1.9), calls]")
    assert json.loads(result['value']) == ['', 'abc', [{'path': 'a', 'offset': 1, 'limit': 1}]]
    assert not repl("await file('a').slice(1, -.5)")['ok']


def test_descriptor_file_redirects_are_writes():
    assert not mode.shell_reads('cat in 1>out')
    assert not mode.shell_reads('cat in 2>/dev/null.txt')
    assert mode.shell_reads('cat in 2>/dev/null 1>&2')


def test_older_function_does_not_overwrite_newer_definition(repl):
    first = repl('f(); function f(){return 1} await new Promise(r => globalThis.resume = r)', pending=True)
    assert repl('function f(){return 2} resume(); f()')['value'] == '2'
    assert json.loads(first.get(timeout=5))['ok']
    assert repl('f()')['value'] == '2'


def test_helper_parameter_is_hygienic_even_during_sync(repl):
    result = repl('f(); function f(){return 1} const __h1 = 2; const __h = f() + __h1')
    assert result['value'] == '3'
    assert repl('__h + f()')['value'] == '4'


def test_retained_promise_keys_keep_identity_and_do_not_lend_ownership(repl):
    repl("""const gate = new Promise(r => globalThis.release = r);
            const p = (async () => {await gate; return await read_file('left').catch(e => e.message)})();
            const keys = new Map([[p, 3]]), members = new Set([p]), box = Object.freeze({p}); 0""")
    result = repl('release(); [keys.get(p), members.has(p), box.p === p, (await p).startsWith("Stopped:"), calls.length]')
    assert json.loads(result['value']) == [3, True, True, True, 0]


def test_vars_hoist_across_blocks_but_not_functions_or_classes(repl):
    result = repl('''const a = x; var x = 3;
        if (true) { var saved = 7; } if (false) var never = 1;
        for (var i = 0; i < 2; i++) saved++;
        for (var {v} of [{v: 4}]) saved += v;
        function nested() { var local = 2; } class C { static {var inner = 1;} }
        [a, x, saved, never]''')
    assert json.loads(result['value']) == [None, 3, 13, None]
    assert not {'inner', 'local'}.intersection(result['names'])
    assert repl('var x; x + saved + v + i')['value'] == '22'


def test_quoted_shell_variables_stop_at_interpolation(repl):
    assert repl('await $`echo "$HOME${"_suffix"}"`.text()')['value'] == 'echo "$HOME""_suffix"'
    assert repl('await $`echo "$env:HOME${"_suffix"}"`.host("win").text()')['value'] == 'echo "${env:HOME}_suffix"'


def test_blank_line_at_unterminated_eof(repl):
    assert repl(r'''await replaceLines('a', 1, 1, "\n"); calls.at(-1).new_string''')['value'] == '\n'


def test_dropped_values_are_not_counted_as_kept(repl):
    result = repl("await read_file('large'); await read_file('small'); throw Error('oops')")
    assert (result['kept_calls'], result['dropped_calls']) == (1, 1)
    assert json.loads(repl('[lastCalls[0].dropped, lastCalls[1].value]')['value']) == [True, 'abc']

    async def render():
        one = mode._Run(mode._Kernel(('u', 1, '')), call=Recorder(), paused=None, owner=())
        one.done = [{'name': 'read_file', 'subject': path, 'status': 'done'} for path in ('large', 'small')]
        return mode._result('', {}, result, '', one, [])[0]

    assert 'lastCalls: 1 kept, 1 dropped' in asyncio.run(render())


def test_outer_read_is_not_hidden_by_an_arrow_parameter(repl):
    repl('const saved = 7')
    assert 'saved' in repl('[saved, [2].map(saved => saved)]')['used']
    assert 'saved' not in repl('[2].map(saved => saved)')['used']


def test_clip_counts_utf16_units_without_splitting_pairs(monkeypatch):
    monkeypatch.setattr(worker, 'RESULT_CHARS', 3)
    monkeypatch.setattr(worker, 'LOG_CHARS', 3)
    pair = '\U0001d11e'
    out = worker._clip({'full': pair * 2, 'value': 'a' + pair, 'logs': [pair * 2]})
    assert out['full_cut'] and out['full'].startswith(pair + '\n[Fuse: return value cut at 2')
    assert out['value'] == 'a' + pair
    assert out['logs'] == pair + '\n[console output cut; 4 characters total]'


def test_overlapping_runs_cannot_extend_cpu_limit(monkeypatch):
    limits = []
    monkeypatch.setattr(worker.resource, 'setrlimit', lambda _, pair: limits.append(pair))
    monkeypatch.setattr(worker.time, 'process_time', lambda: worker.KERNEL_CPU_SECONDS - 10)
    worker._cpu_limit({1})
    assert not limits
    worker._cpu_limit(set())
    assert limits == [(worker.KERNEL_CPU_SECONDS,) * 2]


def test_only_stack_locations_are_rewritten():
    message = 'Error: see code.js:900\nfuse-prelude.js\ncode.js:2:3'
    assert mode._positions(message + '\n    at code.js:2:3\n    at code.js:900:1', 1) == message + '\n    at line 1:3'
    assert mode._positions('code.js:2: SyntaxError: bad code.js:900', 1) == 'line 1: SyntaxError: bad code.js:900'


def test_unbounded_line_digits_are_not_parsed():
    digits = '9' * 5000
    stack = f'SyntaxError: line {digits}\n    at code.js:{digits}:1'
    assert mode._user_lines(stack, 1).startswith(stack)


def test_rotation_of_held_names_is_persisted(monkeypatch):
    saved = []
    monkeypatch.setattr(mode, '_store_held', lambda key, names: saved.append(list(names)))

    async def go():
        kernel = mode._Kernel((1, 2, ''))
        kernel.held = dict(a='number', b='string')
        kernel.stored = dict(kernel.held)
        kernel.hold([['a', 'number']])
        await mode._keep_held(kernel)

    asyncio.run(go())
    assert saved == [['b', 'a']]


def test_cancelled_setup_keeps_restart_notice_and_idle_timer(monkeypatch):
    async def start(kernel):
        kernel._ready(True)

    async def go():
        entered, release = asyncio.Event(), asyncio.Event()

        async def read(fn, key):
            entered.set()
            await release.wait()
            return {}

        monkeypatch.setattr(mode._Kernel, 'start', start)
        monkeypatch.setattr(mode.asyncio, 'to_thread', read)
        monkeypatch.setattr(mode, '_memory_bytes', lambda: (2 << 30, 2 << 30))
        mode._pool_here()
        key = (1, 2, '')
        lost = mode._lost[key] = ('idle', {'a': 'number'})
        task = asyncio.create_task(mode._kernel(key))
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        kernel = mode._pool[key]
        assert kernel.idle and not kernel.idle.cancelled()
        release.set()
        assert await mode._kernel(key) == (kernel, lost, None)
        kernel.kill('done')

    asyncio.run(go())


def test_concurrent_replies_cannot_overrun_budget(monkeypatch):
    monkeypatch.setattr(mode, 'RESULT_BUDGET', 5)

    async def go():
        runner = Recorder({p: ('abc', {'status': 'done'}) for p in 'ab'}, hold=['a'])
        one = mode._Run(FakeKernel(), call=runner, paused=None, owner=())
        for n, path in enumerate('ab', 1):
            one.on_call(msg(n, 'read_file', {'path': path}))
        await asyncio.sleep(0)
        runner.hold['a'].set()
        await settle(one)
        assert one.received == 3 and len(runner.calls) == 2
        assert 'would exceed' in one.k.replies()[1]['error']

    asyncio.run(go())


def test_read_result_obeys_both_limits(monkeypatch):
    monkeypatch.setattr(mode, 'RESULT_BUDGET', 5)
    monkeypatch.setattr(mode, 'MAX_CALLS', 2)

    async def go():
        one = mode._Run(FakeKernel(), call=Recorder(), paused=None, owner=(1, 2))
        ident = mode.keep(one.owner, 'abc')
        for n in range(1, 4):
            one.on_call(msg(n, 'read_result', {'id': ident}))
        assert one.received == 3 and one.started == 2
        replies = one.k.replies()
        assert 'would exceed' in replies[2]['error']
        assert 'at most 2' in replies[3]['error']

    asyncio.run(go())


@pytest.mark.parametrize('during', ['wind_down', 'keep'])
def test_background_cleanup_survives_cancellation(monkeypatch, during):
    async def go():
        moves, entered = Moves(), asyncio.Event()
        kernel = mode._Kernel(('u', 1, ''))
        one = mode._Run(kernel, call=Recorder(), paused=None, owner=())
        original = one.wind_down

        async def block(*args):
            entered.set()
            await asyncio.Event().wait()

        if during == 'keep':
            monkeypatch.setattr(mode, '_keep_held', block)
        else:
            async def wind_down():
                one.wind_down = original
                await block()
            one.wind_down = wind_down
        await mode._detach(one, '1', {'description': 'fake'}, moves.background, '', 0)
        one.settle({'ok': True, 'value': '1'})
        await entered.wait()
        job = moves.jobs['j1']
        job.cancel()
        with pytest.raises(asyncio.CancelledError):
            await job
        assert not kernel.runs and kernel.idle and one.over
        kernel.idle.cancel()

    asyncio.run(go())
