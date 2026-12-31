// Label and number formatting from the runtime modules (static/chat/core.js,
// sidebar/threads.js, agents/live.js): durations, token counts, usage, titles.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const core = require('../../static/chat/core.js');
const { isUntitledThread } = require('../../static/chat/sidebar/threads.js');
const { agentModelParts, createLive } = require('../../static/chat/agents/live.js');

test('turn durations', () => {
  const cases = [[0, '0s'], [400, '0.4s'], [10_000, '10s'], [3_600_000, '1h'], [3_661_000, '1h 1m 1s']];
  for (const [ms, text] of cases) assert.equal(core.formatTurnDuration(ms), text, String(ms));
});

test('safeUrl keeps web, mail and artifact links and refuses everything else', () => {
  const kept = [['https://x', 'https://x'], [' https://x ', 'https://x'], ['HTTP://x.test/p?q=1', 'HTTP://x.test/p?q=1'],
    ['mailto:a@b.test', 'mailto:a@b.test'], ['/a/Ab_9-x', '/a/Ab_9-x'], ['/a/Ab_9-x/content', '/a/Ab_9-x/content'],
    ['/a/Ab_9-x/download', '/a/Ab_9-x/download'], ['/artifacts', '/artifacts']];
  for (const [raw, url] of kept) assert.equal(core.safeUrl(raw), url, raw);
  const refused = ['javascript:alert(1)', ' JavaScript:alert(1)', 'data:text/html,<script>1</script>', 'vbscript:x',
    '//evil.test/x', '/a/x/../y', '/a/x/source', '/a/x/content?x=1', '/a/', '/chat', '/artifacts/x', 'x https://y', '', null, undefined];
  for (const raw of refused) assert.equal(core.safeUrl(raw), '', String(raw));
});

test('escapeHtml escapes every character that can open markup or end an attribute', () => {
  assert.equal(core.escapeHtml(`<a href="x" title='y'>&amp;</a>`), '&lt;a href=&quot;x&quot; title=&#39;y&#39;&gt;&amp;amp;&lt;/a&gt;');
  assert.equal(core.escapeHtml(null), '');
  assert.equal(core.escapeHtml(42), '42');
});

test('sub-second durations stay in ms and hand off above a second', () => {
  const cases = [[0, '0ms'], [450, '450ms'], [999, '999ms'], [999.6, '1.0s'], [1000, '1.0s'], [9500, '9.5s'],
    [10_000, '10s'], [25_000, '25s'], [65_000, '1m 5s'], [-5, ''], [NaN, ''], ['x', ''],
    [9940, '9.9s'], [9960, '10s'], [59_600, '1m']];
  for (const [ms, text] of cases) assert.equal(core.humanMs(ms), text, String(ms));
});

test('byte sizes take the larger unit once they round up to it, in every theme', async () => {
  for (const theme of ['console', 'tail', 'desktop']) {
    const { ccBytes } = (await import(`../../static/themes/${theme}/call-semantics.js`)).create({});
    const cases = [[1023, '1023 bytes'], [1536, '1.5 KB'], [1_048_575, '1 MB'], [5 * 1024 ** 2, '5 MB'], [1024 ** 3 - 1, '1 GB']];
    for (const [n, text] of cases) assert.equal(ccBytes(n), text, `${theme} ${n}`);
  }
});

test('a chat at rest names the background work it waits for, without its subagents\' own commands', () => {
  const { waitingText } = require('../../static/chat/agents/live.js');
  const job = (extra) => ({ state: 'running', ...extra });
  assert.equal(waitingText([], []), '');
  assert.equal(waitingText([{ status: 'completed' }], [job({ state: 'done' }), job({ agent_run_id: 'a1' })]), '');
  assert.equal(waitingText([{ status: 'running' }, { status: 'queued' }], []), '2 background agents');
  assert.equal(waitingText([{ status: 'running' }], [job(), job({ kind: 'monitor' })]), '1 background agent, 1 background command and 1 monitor');
});

test('todo calls stay available to the checklist but never enter transcript activity', () => {
  const { transcriptTools } = require('../../static/chat/traces/semantics.js');
  const { latestTodoState } = require('../../static/chat/transcript/todos.js');
  const call = { id: 'code', name: 'run_code', status: 'done' };
  const plan = { id: 'plan', name: 'todo_write', status: 'done', todos: [{ content: 'Ship it', status: 'pending' }] };
  const msg = { tools: [plan, call, ...['running', 'error', 'interrupted'].map(status => ({ name: 'todo_write', status }))] };
  assert.deepEqual(transcriptTools(msg.tools), [call]);
  assert.equal(latestTodoState(msg).items[0].content, 'Ship it');
  assert.equal(createLive({}).agentActivitySummary({ tool_counts: { todo_write: 3 } }), '');
});

test('after a compaction the plan is the list the reply worked from, else none, never an older one', () => {
  const { latestTodoState } = require('../../static/chat/transcript/todos.js');
  const msg = { id: 'm', tools: [{ id: 't', name: 'todo_write', todos: [{ content: 'Ship it', status: 'pending' }] }] };
  assert.equal(latestTodoState(msg).items[0].content, 'Ship it');
  Object.assign(msg, { tools: [], segments: [{ type: 'marker', kind: 'compaction', text: 'x' }] });
  assert.equal(latestTodoState(msg).items[0].content, 'Ship it');
  assert.equal(latestTodoState({ ...msg, segments: [], _todoLast: msg._todoLast }), null, 'a reply without a compaction shows only its own calls');
});

test('streamed todo updates revisit steered tools but not the settled prefix', () => {
  const { S } = require('../../static/chat/state.js');
  const { createTodos } = require('../../static/chat/transcript/todos.js');
  let oldReads = 0, liveReads = 0;
  const old = { role: 'assistant', get tools() { oldReads++; return []; } };
  const steered = { role: 'assistant', tools_live: true, get tools() { liveReads++; return []; } };
  S.messages = [old, steered, { id: 'a', role: 'assistant' }];
  S.streaming = true;
  S.activeRun = { message_id: 'a' };
  S.todoSections = { main: {}, agent: {} };
  const todos = createTodos({});
  todos.syncTodoSections();
  const initial = [oldReads, liveReads];
  todos.syncTodoSections();
  assert.equal(oldReads, initial[0]);
  assert.ok(liveReads > initial[1]);
  S.messages = S.messages.slice();
  todos.syncTodoSections();
  assert.ok(oldReads > initial[0]);
});

test('a Desktop todo row says what the call changed since the list before it', async () => {
  const { todoChangeText } = (await import('../../static/themes/desktop/tool-formatting.js')).create({});
  const list = (...statuses) => statuses.map((status, index) => ({ id: String(index + 1), content: `todo ${index + 1}`, status }));
  assert.equal(todoChangeText([], list('pending', 'pending', 'pending')), 'Added 3 todos');
  assert.equal(todoChangeText(list('pending', 'pending'), list('completed', 'completed')), 'Marked 2 todos finished');
  assert.equal(todoChangeText(list('in_progress', 'pending'), list('completed', 'in_progress', 'pending', 'pending')), 'Added 2 todos, marked 1 finished, started 1');
  assert.equal(todoChangeText(list('pending', 'pending'), list('pending')), 'Removed 1 todo');
  assert.equal(todoChangeText(list('pending'), list('cancelled')), 'Cancelled 1 todo');
  // Nothing to compare with (a subagent's list), or nothing changed.
  assert.equal(todoChangeText(null, list('pending')), 'Updated todos');
  assert.equal(todoChangeText(list('pending'), list('pending')), 'Updated todos');
});

test('think tags split as the server does: openers only at the start, closers outside code', () => {
  const split = (text) => { const r = core.splitThink(text); return [r.reasoning, r.content, r.inThink]; };
  const F = '```';
  assert.deepEqual(split('<think>plan</think>Answer'), ['plan', 'Answer', false]);
  assert.deepEqual(split('<think>plan so f'), ['plan so f', '', true], 'a streaming thought stays open');
  assert.deepEqual(split('<think>a</think> <thinking>b</thinking>C'), ['ab', ' C', false]);
  assert.deepEqual(split('Use <think> tags.\nMore'), ['', 'Use <think> tags.\nMore', false], 'an opener after visible text is prose');
  assert.deepEqual(split('Write `</think>` here'), ['', 'Write `</think>` here', false], 'quoted in an inline span');
  assert.deepEqual(split(`${F}\n<think>x</think>\n${F}\nok`), ['', `${F}\n<think>x</think>\n${F}\nok`, false], 'quoted in a fence');
  assert.deepEqual(split('<think>tag `</think>` ends</think>Done'), ['tag `</think>` ends', 'Done', false]);
  assert.deepEqual(split('opened by the prompt</think>Answer'), ['', 'opened by the promptAnswer', false], 'a bare closer is dropped');
  assert.deepEqual(split('<think>a `b </think>'), ['a `b </think>', '', true], 'a span that may still close holds the closer as text');
  assert.deepEqual(split('<think>a `b </think>\nAnswer'), ['a `b ', '\nAnswer', false], 'until its line settles');
  assert.deepEqual(split('<think>a</thi'), ['a</thi', '', true], 'a partial tag is text');
});

test('reasoning deltas take the first key set, never several', () => {
  const reasoning = (delta) => core.deltaParts({ choices: [{ delta }] }).reasoning;
  assert.equal(reasoning({ reasoning_content: 'same', reasoning: 'same' }), 'same');
  assert.equal(reasoning({ reasoning_content: '', thinking: 't' }), 't');
  assert.equal(core.deltaParts({ choices: [{ delta: {} }], reasoning_text: 'top' }).reasoning, 'top');
});

test('token counts abbreviate at thousand and million', () => {
  const cases = [[0, '0'], [999, '999'], [1000, '1k'], [1500, '1.5k'], [9999, '10k'], [10_500, '11k'],
    [999_999, '1M'], [1_000_000, '1M'], [1_500_000, '1.5M'], [12_000_000, '12M'], [-7, '0'], [NaN, '0']];
  for (const [n, text] of cases) assert.equal(core.formatTokens(n), text, String(n));
});

test('usage splits input and output tokens', () => {
  assert.equal(core.usageInOut(null), null);
  assert.equal(core.usageInOut('nope'), null);
  assert.deepEqual({ ...core.usageInOut({ prompt_tokens: 10, output_tokens: 5 }) }, { inn: 10, out: 5 });
  assert.deepEqual({ ...core.usageInOut({ input_tokens: 7, completion_tokens: 2 }) }, { inn: 7, out: 2 });
  assert.deepEqual({ ...core.usageInOut({ prompt_tokens: 3, input_tokens: 9 }) }, { inn: 3, out: 0 }, 'prompt_tokens wins');
  assert.equal(core.usageInOut({ prompt_tokens: 0, output_tokens: 0 }), null, 'no usage recorded');
  assert.deepEqual({ ...core.usageInOut({ prompt_tokens: -5, output_tokens: '3' }) }, { inn: 0, out: 3 }, 'never negative');
  assert.equal(core.usageInOut({ prompt_tokens: 'x' }), null);
});

test('turn meta shows output tokens and elapsed time', () => {
  const bits = core.formatTurnMeta({ usage: { prompt_tokens: 100, output_tokens: 500 }, elapsedMs: 1500 });
  assert.deepEqual(bits.map((b) => ({ ...b })), [
    { text: '500 tok', title: '500 output tokens this reply' },
    { text: '1.5s', title: '1.5s elapsed' },
  ]);
  assert.equal(core.formatTurnMeta({ usage: { prompt_tokens: 100 } }).length, 0, 'output tokens only');
});

test('untitled threads hide their title', () => {
  for (const thread of [null, {}, { title: '   ' }, { title: 'New Chat' }, { kind: 'project', project_name: 'Fuse', title: ' fuse ' }]) {
    assert.equal(isUntitledThread(thread), true, JSON.stringify(thread));
  }
  assert.equal(isUntitledThread({ title: 'Fix the router' }), false);
  assert.equal(isUntitledThread({ kind: 'project', project_name: 'Fuse', title: 'Fuse Dev' }), false);
  assert.equal(isUntitledThread({ project_name: 'Fuse', title: 'Fuse' }), false, 'only project threads borrow the project name');
});

test('a subagent that reported stays running while its background commands run', async () => {
  const jobsFor = (id) => (id === 'a' ? [{}, {}] : []);
  const live = createLive({ ui: {}, jobs: { jobsFor } });
  assert.equal(live.agentStatusText({ id: 'a', status: 'completed' }), 'running');
  assert.equal(live.agentStatusText({ id: 'b', status: 'completed' }), 'completed');
  const panels = (await import('../../static/themes/desktop/work-panels.js')).create({
    agentModelParts,
    agentLive: (status) => status === 'running', agentDurationSeconds: () => 30, ccAgentLastCall: () => '',
    agentStatusText: live.agentStatusText, jobsFor, escapeHtml: String, agentIsStalled: () => false,
    agentResumeAvailable: () => false, formatActivityClock: (secs) => `${secs}s`, agentsRows: [],
  });
  const html = panels.agentRowHtml({ id: 'a', description: 'Audit', status: 'completed' });
  assert.match(html, /class="chat-agents-doing">2 commands running</);
  assert.match(html, /dk-ar is-running is-running/);
});

test('agent activity uses the latest useful description or a short subject, not private output', () => {
  const { agentLastCall } = require('../../static/chat/agents/activity.js');
  const script = { name: 'run_code', status: 'running', description: 'Check\n the build' };
  assert.equal(agentLastCall([script, { name: 'todo_write' }]), 'Check the build');
  assert.equal(agentLastCall([script, { name: 'search_replace', path: 'C:\\repo\\src\\main.py' }]), 'Update main.py');
  assert.equal(agentLastCall([{ name: 'read_file', path: '/repo/lib/api.js' }, { name: 'grep', kind: 'not_run' }]), 'Read api.js');
  assert.equal(agentLastCall([{ name: 'run_terminal_command', command: 'private arguments', output: 'private' }]), 'Run command');
  assert.equal(agentLastCall([null, { name: 'todo_write' }]), '');
});

test('a report uses the tally of its own leg, not the active or next leg', () => {
  const { agentReportSummary } = require('../../static/chat/agents/activity.js');
  const row = { status: 'running', delivery_generation: 'b', prior_counts: { '': { search_tools: 1, load_skill: 2, read_file: 24 } },
    tool_counts: { run_code: 2, read_file: 1, todo_write: 3 } };
  assert.equal(agentReportSummary(row), 'Ran 1 tool, 2 skills, 24 files');
  assert.equal(agentReportSummary(row, 'b'), '');
  row.status = 'completed';
  assert.equal(agentReportSummary(row, 'b'), 'Ran 1 file');
  assert.equal(agentReportSummary(row, 'other'), '');
  assert.equal(agentReportSummary({ tool_counts: {} }), 'No tool calls');
  assert.equal(agentReportSummary({ tool_counts: { run_code: 1 } }), 'Ran 1 script');
  assert.equal(agentReportSummary(null), '');
});

test('agent activity counts are plural past one', () => {
  const { agentActivitySummary } = require('../../static/chat/agents/live.js');
  const row = { tool_counts: { read_file: 6, search_replace: 1, web_search: 2, recall: 3, search_tools: 1 } };
  assert.equal(agentActivitySummary(row), 'Ran 6 files, 1 edit, 2 searches, 3 memories, 1 tool');
});

test('agent activity counts calls inside run_code but not run_code itself', () => {
  const { agentActivitySummary } = require('../../static/chat/agents/live.js');
  assert.equal(agentActivitySummary({ tool_counts: { run_code: 2, run_terminal_command: 2, fetch_url: 1, remember: 1, recall: 1 } }), 'Ran 2 shells, 1 fetch, 2 memories');
  assert.equal(agentActivitySummary({ tool_counts: { run_code: 1 } }), '');
});

test('agent rows say stopping only while the stopped agent is still live', () => {
  const live = createLive({ ui: { formatActivityClock: (secs) => `${Math.round(secs)}s` } });
  const ago = (secs) => new Date(Date.now() - secs * 1000).toISOString();
  assert.equal(live.agentStatusText({ status: 'running', cancel_requested: true, cancel_requested_at: ago(1) }), 'stopping');
  assert.equal(live.agentStatusText({ status: 'running', cancel_requested: true, cancel_requested_at: ago(40) }), 'wedged · force stop');
  assert.equal(live.agentStatusText({ status: 'cancelled', cancel_requested: true, cancel_requested_at: ago(40) }), 'stopped');
  assert.equal(live.agentStatusText({ status: 'completed', cancel_requested: true, cancel_requested_at: ago(40) }), 'completed');
});

test('desktop status line: a thought is one word, whatever it says', async () => {
  const status = (await import('../../static/themes/desktop/live-status.js')).create({});
  const thinking = { segments: [{ type: 'reasoning', text: 'x\n**Checking the FK delete rules**\ny' }] };
  assert.equal(status.ccThinkingState(thinking, 'thinking'), 'thinking', 'no heading from the thought');
  assert.equal(status.ccThinkingState({ segments: [{ type: 'reasoning', text: 'plain' }] }, 'thinking'), 'thinking');
  assert.equal(status.ccThinkingState(thinking, 'writing'), '', 'only while thinking');
});

test('desktop status line: one word between calls, each line held long enough to read, the turn clock throughout', async (t) => {
  const lexicon = (await import('../../static/themes/desktop/verb-lexicon.js')).create({});
  const words = (await import('../../static/themes/desktop/call-semantics.js')).create(lexicon);
  let now = 1_000_000;
  t.mock.method(Date, 'now', () => now);
  let activity = { phase: 'thinking' };
  const status = (await import('../../static/themes/desktop/live-status.js')).create({
    ccFlat: words.ccFlat, ccRunningForm: words.ccRunningForm, ccLiveText: () => '', ccPathHint: () => '',
    currentActivity: () => activity, liveElapsedSeconds: () => 5, ccDuration: (ms) => `${ms / 1000}s`,
    isSearchTool: () => false, toolBackground: () => false, executionState: () => '', displayCommand: (trace) => trace.command,
  });
  const msg = { segments: [{ type: 'reasoning', text: 'plain' }], tools: [] };
  const line = () => status.formatConsoleLiveStatus(msg);
  assert.equal(line().verb, 'Thinking…');
  assert.equal(line().phase, 'thinking');
  assert.deepEqual(line().meta, { clock: '5s' }, 'the turn clock');
  activity = { phase: 'working', current: { id: 'run-1', name: 'run_terminal_command', description: 'Run the test suite twice', command: 'make test', started_ms: now } };
  now += 300;
  assert.equal(line().verb, 'Thinking…', 'a line shown 300ms ago stays up');
  now += 500;
  assert.equal(line().verb, 'Running the test suite twice…');
  assert.equal(line().key, 'run-1', 'the line names its call, for the live pane');
  assert.deepEqual(line().meta, { clock: '5s' }, 'a command keeps the turn clock; its own time is in the live pane');
  // The call ends, the request goes out, the thought starts: no past tense, one word.
  for (const phase of ['working', 'waiting', 'starting', 'thinking']) {
    activity = { phase };
    now += 800;
    assert.equal(line().verb, 'Thinking…', phase);
  }
  activity = { phase: 'queued' };
  assert.equal(line().verb, 'Queued…', 'a line up long enough gives way at once');
  activity = { phase: 'thinking' };
  now += 100;
  assert.equal(line().verb, 'Queued…', 'held');
  activity = { phase: 'stopping' };
  assert.equal(line().verb, 'Stopping…', 'a stop shows at once');
});

test('tail status line: the token count keeps its place between rounds', async () => {
  for (const theme of ['tail']) {
    let activity = { phase: 'writing' };
    const status = (await import(`../../static/themes/${theme}/live-status.js`)).create({
      currentActivity: () => activity, liveElapsedSeconds: () => 5, ccDuration: (ms) => `${ms / 1000}s`,
      usageInOut: () => null, estimateChars: (text) => Math.ceil(text.length / 4), estimateTrace: () => 0,
      ccGenSpeed: () => null, toolPresentation: () => ({ running: true }), ccFlat: (text) => text, ccRunningForm: () => null,
      isSearchTool: () => false, executionState: () => '', liveMeter: null,
    });
    const msg = { id: 'm', content: '', reasoning: '', tools: [], segments: [] };
    const meta = () => status.formatConsoleLiveStatus(msg).meta;
    assert.equal(meta(), '', `${theme}: nothing to count yet`);
    msg.content = 'x'.repeat(40);
    assert.equal(meta(), '(5s, ↓ 10 tokens)', theme);
    activity = { phase: 'working', current: { id: 't1', name: 'read_file' } };
    msg.tools.push(activity.current);
    assert.equal(meta(), '(5s, ↑ 0 tokens)', `${theme}: a new round starts at 0 instead of dropping the count`);
  }
});

async function consoleStatus(t) {
  const { ccGenSpeed } = (await import('../../static/themes/console/call-semantics.js')).create({});
  const at = { now: 1_000_000, activity: { phase: 'waiting' }, seconds: 5 };
  t.mock.method(Date, 'now', () => at.now);
  const status = (await import('../../static/themes/console/live-status.js')).create({
    ccGenSpeed, currentActivity: () => at.activity, liveElapsedSeconds: () => at.seconds, isSearchTool: (name) => name === 'web_search',
  });
  return { at, line: (msg) => status.formatConsoleLiveStatus(msg) };
}

test('console status line: one plain word for whatever the turn does', async (t) => {
  const { at, line } = await consoleStatus(t);
  const call = (name, extra) => ({ phase: 'working', current: { id: 'c', name, ...extra } });
  const cases = [[{ phase: 'thinking' }, 'Thinking'], [{ phase: 'writing' }, 'Writing'], [{ phase: 'calling', tool: 'grep' }, 'Writing'],
    [{ phase: 'starting' }, 'Waiting'], [{ phase: 'queued' }, 'Queued'], [{ phase: 'asking' }, 'Needs you'], [{ phase: 'stopping' }, 'Stopping'],
    [call('run_code', { description: 'Build and test connectors' }), 'Running code'], [call('run_terminal_command'), 'Running code'],
    [call('web_search'), 'Searching'], [call('fetch_url'), 'Searching'], [call('spawn_subagent'), 'Waiting'], [call('read_file'), 'Working'],
    [call('web_search', { parent: 'script' }), 'Running code'], [{ phase: 'working' }, 'Working']];
  for (const [activity, word] of cases) {
    at.activity = activity;
    assert.equal(line({ tools: [{ id: 'script', name: 'run_code' }] }).verb, word, JSON.stringify(activity));
  }
});

test('console status line: a word holds long enough to read, short steps never show, a prompt or a stop shows at once', async (t) => {
  const { at, line } = await consoleStatus(t);
  const msg = {};
  const after = (ms, phase, current) => { at.now += ms; at.activity = { phase, current }; return line(msg).verb; };
  const code = { id: 'c', name: 'run_code' };
  assert.equal(after(0, 'thinking'), 'Thinking');
  assert.equal(after(3000, 'working', code), 'Thinking', 'a step that just began');
  assert.equal(after(300, 'thinking'), 'Thinking', 'and was gone in 300ms');
  assert.equal(after(100, 'working', code), 'Thinking');
  assert.equal(after(400, 'working', code), 'Running code');
  assert.equal(after(1500, 'waiting'), 'Running code', 'held for its 2s');
  assert.equal(after(1500, 'waiting'), 'Running code', 'a gap between steps is no news');
  assert.equal(after(500, 'waiting'), 'Waiting', 'until it lasts');
  assert.equal(after(50, 'asking'), 'Needs you');
  assert.equal(after(50, 'working', code), 'Running code', 'answered: back at once');
  assert.equal(after(50, 'stopping'), 'Stopping');
  // Steps faster than the hold: one change each 2s at most, never a stale word for good.
  const flips = [];
  const busy = {};
  for (let i = 0; i < 200; i += 1) {
    at.now += 100;
    at.activity = i % 12 < 6 ? { phase: 'writing' } : { phase: 'working', current: { id: 'r', name: 'read_file' } };
    const { verb } = line(busy);
    if (flips.at(-1)?.verb !== verb) flips.push({ verb, now: at.now });
  }
  assert.ok(flips.length > 1);
  flips.slice(1).forEach((flip, i) => assert.ok(flip.now - flips[i].now >= 2000, JSON.stringify(flips)));
});

test('console status line: the speed shows only while tokens arrive', async (t) => {
  const { at, line } = await consoleStatus(t);
  const msg = { streamGen: 900, streamMs: 9000, usage: { gen_chars: 1 } };
  const speed = (ms, phase, out, took, current) => {
    at.now += ms;
    at.activity = { phase, current };
    Object.assign(msg, { streamGen: out, streamMs: took });
    return line(msg).meta.speed;
  };
  assert.equal(speed(0, 'writing', 900, 9000), '', 'a count from before the page opened says nothing about now');
  assert.equal(speed(200, 'writing', 1000, 10_000), '100 tok/s');
  assert.equal(speed(200, 'writing', 1100, 10_000), '100 tok/s', 'redrawn once a second');
  assert.equal(speed(900, 'writing', 1200, 10_000), '120 tok/s');
  assert.equal(speed(200, 'working', 1200, 10_000, { id: 'c', name: 'run_code' }), '', 'gone the moment code runs, under a held word too');
  assert.equal(speed(3000, 'writing', 0, 0), '');
  assert.equal(speed(500, 'writing', 40, 400), '100 tok/s', 'the next call has its own speed');
  assert.equal(speed(999, 'writing', 40, 400), '100 tok/s');
  assert.equal(speed(1, 'writing', 40, 400), '', 'gone a second after the last token');
});

test('console status line: the clock keeps its width', async (t) => {
  const { at, line } = await consoleStatus(t);
  for (const [seconds, text] of [[null, '0s'], [59.9, '59s'], [60, '1m 00s'], [549, '9m 09s'], [3599, '59m 59s'], [3600, '1h 00m'], [93_600, '1d 02h']]) {
    at.seconds = seconds;
    assert.equal(line({}).meta.clock, text);
  }
  const msg = {};
  const shown = [5, 4.2, 5, 6, 300, 6].map((seconds) => { at.seconds = seconds; return line(msg).meta.clock; });
  assert.deepEqual(shown, ['5s', '5s', '5s', '6s', '5m 00s', '6s'], 'no step back for a checkpoint; a guess far off gives way');
});

test('console: a call waiting on a permission reads as the user\'s turn until it is answered or runs out', async (t) => {
  const had = globalThis.window;
  globalThis.window = { matchMedia: () => ({ matches: false }) };
  t.after(() => { globalThis.window = had; });
  let left = 30;
  let asking = true;
  const dock = (await import('../../static/themes/console/live-dock.js')).create({
    activeRun: { id: 'r', message_id: 'm', status: 'running' }, agentRun: { id: 'c', message_id: 'cm', status: 'running' }, mainAgentAsking: () => asking, groupTraces: () => [], runIsStopping: () => false, lastCurrentTrace: () => null, assistantSegments: () => [], permLeftS: () => left,
  });
  const ask = { id: 'p', kind: 'tool_permission', status: 'pending' };
  const main = () => dock.currentActivity({ id: 'm', tools: [], segments: [] }, [], true).phase;
  assert.equal(main(), 'asking');
  asking = false;
  assert.equal(main(), 'waiting');
  const phase = () => dock.currentActivity({ id: 'cm', tools: [], segments: [], permissions: [ask] }, [], true).phase;
  assert.equal(phase(), 'asking', 'a subagent by its own prompts');
  left = 0;
  assert.equal(phase(), 'waiting');
  left = 30;
  ask.status = 'allowed';
  assert.equal(phase(), 'waiting');
});

test('an auto-compaction mid-turn is the status line in every view', async (t) => {
  const had = globalThis.window;
  globalThis.window = { matchMedia: () => ({ matches: false }) };
  t.after(() => { globalThis.window = had; });
  const run = { id: 'r', message_id: 'm', status: 'running' };
  const msg = { id: 'm', tools: [], segments: [] };
  for (const theme of ['console', 'tail', 'desktop']) {
    let compacting = true;
    const child = { id: 'c', message_id: 'cm', status: 'running', compaction: { meter: { compacting: true } } };
    const dock = (await import(`../../static/themes/${theme}/live-dock.js`)).create({
      mainAgentAsking: () => false, activeRun: run, agentRun: child, get compacting() { return compacting; }, groupTraces: () => [], runIsStopping: () => false,
      lastCurrentTrace: () => null, assistantSegments: () => [],
    });
    assert.equal(dock.currentActivity(msg, [], true).phase, 'compacting', theme);
    compacting = false;
    assert.equal(dock.currentActivity(msg, [], true).phase, 'waiting', `${theme}: then the turn goes on`);
    assert.equal(dock.currentActivity({ id: 'cm', tools: [], segments: [] }, [], true).phase, 'compacting', `${theme}: a subagent by its own meter`);
    const status = (await import(`../../static/themes/${theme}/live-status.js`)).create({
      currentActivity: () => ({ phase: 'compacting' }), liveElapsedSeconds: () => 0,
    });
    if (theme === 'console') assert.equal(status.formatConsoleLiveStatus({}).verb, 'Compacting', theme);
    else assert.equal(status.ccSpinnerState({ phase: 'compacting' }), 'compacting', theme);
  }
});

test('desktop live pane: what the line names, a run_code with the calls its code makes', async () => {
  const dock = (await import('../../static/themes/desktop/live-dock.js')).create({});
  const msg = { tools: [{ id: 'a', name: 'read_file' }, { id: 'b', name: 'run_terminal_command' }, { id: 'c', name: 'run_code' },
    { id: 'c1', name: 'grep', parent: 'c' }, { id: 'c2', name: 'read_file', parent: 'c' }] };
  assert.equal(dock.paneTrace(msg, 'b').id, 'b', 'the call the line names, not the newest');
  assert.equal(dock.paneTrace(msg, ''), null, 'a line that names no call shows none');
  assert.equal(dock.paneTrace(msg, 'c').id, 'c', 'code shows as itself');
  assert.equal(dock.paneTrace(msg, 'c2').id, 'c', 'a call its code made shows as part of the code');
  assert.deepEqual(dock.paneCalls(msg, msg.tools[2]).map((t) => t.id), ['c1', 'c2'], 'its calls, in the order they started');
  assert.deepEqual(dock.paneCalls(msg, msg.tools[1]), [], 'any other call has none');
  const thought = { segments: [{ type: 'reasoning', text: 'old' }, { type: 'tool', id: 'a' },
    { type: 'reasoning', text: '**Checking the loop**\nIt exits' }, { type: 'reasoning', text: 'then more' }] };
  assert.equal(dock.paneThought(thought), 'Checking the loop\nIt exits\n\nthen more', 'the newest thought only, without its markdown marks');
});

test('desktop rows read as sentences: a described command in the past tense once it finished, a file by name then folder', async () => {
  const lexicon = (await import('../../static/themes/desktop/verb-lexicon.js')).create({});
  const words = (await import('../../static/themes/desktop/call-semantics.js')).create(lexicon);
  const rows = (await import('../../static/themes/desktop/tool-formatting.js')).create({
    ...words, escapeHtml: String, ccCallClockHtml: () => '', ccLiveText: () => '', ccSedEdit: () => null,
    ccExitMeaning: (_command, exit) => ({ isError: exit > 0 }), shellExitCode: (trace) => trace.exit_code ?? null,
    toolBackground: () => false, sessionProject: () => null, messages: [],
    consoleVerb: (name) => ({ run_terminal_command: 'Run', read_file: 'Read', grep: 'Search', list_dir: 'List' })[name],
  });
  const text = (trace, presentation = { state: 'done' }) => rows.consoleCallHtml(trace, presentation).replace(/<[^>]*>|[()]/g, '');
  const run = { name: 'run_terminal_command', command: 'make test', description: 'Run the test suite twice' };
  assert.equal(text(run), 'Ranthe test suite twice', 'the inflected verb is its own word, the rest the subject');
  assert.equal(text({ ...run, exit_code: 2 }, { state: 'warning' }), 'Failed to runthe test suite twice', 'a failed one says so: it did not do what it says');
  assert.equal(text(run, { state: 'interrupted', interrupted: true }), 'Stopped runningthe test suite twice', 'so does one cut short');
  assert.equal(text({ name: 'read_file', path: 'app/main.py' }, { state: 'error', failed: true }), 'Failed to readmain.py in app', 'a failed read did not read');
  assert.equal(text({ ...run, description: 'Unit tests' }), 'RanUnit tests', 'no verb to inflect: the verb stays its own word');
  assert.equal(text({ name: 'read_file', path: 'app/main.py' }), 'Readmain.py in app');
  assert.equal(text({ name: 'read_file', path: 'README.md' }), 'ReadREADME.md');
  assert.equal(text({ name: 'grep', pattern: 'def main', path: 'app' }), 'Searched"def main" in app');
  const root = { project_root: '/srv/demo', path: '/srv/demo' };
  assert.equal(text({ name: 'grep', pattern: 'x', ...root }), 'Searched"x"', 'the project folder itself is not "in ."');
  assert.equal(text({ name: 'list_dir', ...root }), 'Listeddemo', 'it reads by its name');
});

test('desktop rows say a call the step gate held back did not run, for every tool it holds back', async () => {
  const lexicon = (await import('../../static/themes/desktop/verb-lexicon.js')).create({});
  const words = (await import('../../static/themes/desktop/call-semantics.js')).create(lexicon);
  const rows = (await import('../../static/themes/desktop/tool-formatting.js')).create({
    ...words, escapeHtml: String, ccCallClockHtml: () => '', ccLiveText: () => '', ccSedEdit: () => null,
    ccExitMeaning: (_command, exit) => ({ isError: exit > 0 }), shellExitCode: (trace) => trace.exit_code ?? null,
    toolBackground: () => false, sessionProject: () => null, messages: [], executionState: () => '', isShellExecTool: () => false,
    consoleVerb: (name) => ({ run_terminal_command: 'Run', write_file: 'Write', search_replace: 'Edit', monitor: 'Monitor', kill_command: 'Stop', run_code: 'Code', copy_file: 'Copy' })[name],
  });
  const failed = { state: 'error', failed: true };
  const text = (trace) => rows.consoleCallHtml({ kind: 'not_run', status: 'error', ...trace }, failed).replace(/<[^>]*>|[()]/g, ' ').replace(/\s+/g, ' ').trim();
  assert.equal(text({ name: 'run_terminal_command', command: 'git tag v1.4.0', description: 'Tag the release' }), 'Did not run Tag the release');
  assert.equal(text({ name: 'run_terminal_command', command: 'make test', description: 'Run the test suite' }), 'Did not run the test suite', 'not "Failed to run"');
  assert.equal(text({ name: 'run_terminal_command', command: 'git tag v1.4.0' }), 'Did not run git tag v1.4.0');
  assert.equal(text({ name: 'write_file', path: 'app/main.py' }), 'Did not write main.py in app');
  assert.equal(text({ name: 'search_replace', path: 'app/main.py' }), 'Did not edit main.py in app');
  assert.equal(text({ name: 'copy_file', path: '/tmp/app.tar.gz', to_host: ['web1', 'web2'] }), 'Did not copy app.tar.gz → web1, web2');
  assert.equal(text({ name: 'monitor', description: 'errors in app.log' }), 'Did not watch “errors in app.log”');
  assert.equal(text({ name: 'kill_command', description: 'the dev server' }), 'Did not stop “the dev server”');
  assert.equal(rows.rowSentence('Build the release', failed, false, true).lead, 'Did not build', 'a described script too');
});

test('a copy_file row names the file and where it went, then how many hosts took it, in every theme', async () => {
  const done = { name: 'copy_file', status: 'done', host: 'build', path: '/tmp/app.tar.gz', to_host: ['web1', 'web2'],
    dests: [{ host: 'web1', path: '/tmp/app.tar.gz', status: 'done' }, { host: 'web2', path: '/srv/app.tar.gz', status: 'done', existed: true }] };
  for (const theme of ['console', 'tail', 'desktop']) {
    const { toolSubject } = (await import(`../../static/themes/${theme}/tool-formatting.js`)).create({ isShellExecTool: () => false });
    assert.equal(toolSubject(done), 'app.tar.gz → web1, web2', theme);
    assert.equal(toolSubject({ name: 'copy_file', path: 'C:\\builds\\app.zip', to_host: ['win1'] }), 'app.zip → win1', `${theme}: a Windows path by its name too`);
    const { consoleResultLine } = (await import(`../../static/themes/${theme}/tool-results.js`)).create({ isSearchTool: () => false });
    assert.equal(consoleResultLine(done, {}), '2 hosts', theme);
    assert.equal(consoleResultLine({ ...done, to_host: ['web1'], dests: [done.dests[0]] }, {}), '1 host', `${theme}: the call names it`);
    assert.equal(consoleResultLine({ ...done, status: 'running', dests: undefined, output: 'Copying 48.0 MB of 800.0 MB\nCopying 120.0 MB of 800.0 MB' }, { running: true }),
      'Copying 120.0 MB of 800.0 MB', `${theme}: the newest progress line`);
    assert.equal(consoleResultLine({ ...done, status: 'error', error: 'web2: permission denied' }, { failed: true }), 'web2: permission denied', theme);
  }
});

test('a held-back call reads its reason in the user\'s words, in every theme', async () => {
  const gate = (cause) => `[Fuse] Not run: ${cause} earlier in this step. Calls that change a host run in order and stop at the first failure. Send this call again when it is still needed.`;
  for (const theme of ['console', 'tail', 'desktop']) {
    const { ccNotRun, ccErrorFold } = (await import(`../../static/themes/${theme}/call-semantics.js`)).create({ providerErrorLine: String, renderAnsi: String });
    const said = (error) => ccNotRun({ kind: 'not_run', error });
    assert.equal(said(gate('run_terminal_command scripts/test.sh exited 1')), 'Not run: scripts/test.sh exited 1 earlier in this step', theme);
    assert.equal(said(gate('write_file app/x.py failed')), 'Not run: app/x.py failed earlier in this step', theme);
    assert.equal(said(gate('run_code failed')), 'Not run: run_code failed earlier in this step', `${theme}: no subject keeps the tool's name`);
    assert.equal(said('Not run for another reason.'), 'Not run for another reason.', `${theme}: another shape stays whole`);
    assert.equal(ccNotRun({ kind: undefined, error: gate('x failed') }), '', `${theme}: only a held-back call`);
    const fold = ccErrorFold([said(gate('run_terminal_command scripts/test.sh exited 1'))]);
    assert.doesNotMatch(fold.status + fold.preview, /Error: Not run/, `${theme}: no "Error:" before "Not run"`);
  }
});

test('a Console folded error is its first sentence, cut short; the open keeps it whole', async () => {
  const { ccErrorFold } = (await import('../../static/themes/console/call-semantics.js')).create({ providerErrorLine: String, renderAnsi: String });
  const long = "Unknown tool 'read_result'. read_result is a function inside run_code's code, not a tool: call it there.";
  const fold = ccErrorFold([long]);
  assert.equal(fold.status, 'unknown tool');
  assert.equal((fold.full + (fold.openStatus || '')).split(long).length - 1, 1, 'the row opens to the whole error, once');
  assert.equal(fold.errorDetail, true, 'which takes the place of the short one');
  assert.ok(ccErrorFold(['x'.repeat(200)]).status.length <= 36);
  const short = ccErrorFold(['HTTP 404']);
  assert.equal(short.status, 'HTTP 404');
  assert.equal(short.full, '', 'a short error has nothing to open');
});

test('a row prints its error once, whatever its output repeats, in every theme', async () => {
  const { wakeStepTrace } = await import('../../static/chat/traces/semantics.js');
  const { completionRowHtml } = await import('../../static/themes/agent-report.js');
  const long = 'the connector refused the request because the remote side closed its stream before the reply was complete';
  const failed = { running: false, failed: true, interrupted: false };
  for (const theme of ['console', 'tail', 'desktop']) {
    const deps = { providerErrorLine: String, renderAnsi: String, escapeHtml: String, ccFlat: (text) => String(text || '').replace(/\s+/g, ' ').trim(),
      cleanToolOutput: (_trace, text) => text, executionState: (trace) => trace.execution_status || '', executionIdentity: () => 'j1', toolBackground: () => false,
      shellExitCode: () => null, ccExitMeaning: () => ({}), displayCommand: (trace) => trace.command, consoleTruncationNote: () => '', ccDuration: String,
      consoleDetailHtml: (trace) => trace.output, callBoxHtml: ({ body = '', note = '' }) => body + note, agentsRows: [] };
    Object.assign(deps, (await import(`../../static/themes/${theme}/call-semantics.js`)).create(deps));
    const { consoleOnlyFold, completionBodyHtml } = (await import(`../../static/themes/${theme}/call-progress.js`)).create(deps);
    if (completionBodyHtml) deps.completionBodyHtml = completionBodyHtml;
    const opened = (trace) => { const fold = consoleOnlyFold(trace, failed); return (fold.openStatus || (fold.errorDetail ? '' : fold.status)) + fold.preview + fold.full; };
    const times = (html, text) => html.split(text).length - 1;
    for (const name of ['search_replace', 'copy_file', 'fetch_url']) {
      assert.equal(times(opened({ name, status: 'error', error: long, output: `Error: ${long}` }), long), 1, `${theme}: ${name}`);
    }
    const command = { name: 'run_terminal_command', status: 'error', command: 'make', error: long, execution_status: 'failed' };
    assert.equal(times(opened({ ...command, output: '' }), long), 1, `${theme}: a command with no output`);
    const shell = opened({ ...command, output: `step one\n${long}` });
    assert.equal(times(shell, long), 1, `${theme}: a command whose output ends in its error`);
    assert.match(shell, /step one/, theme);
    const copied = opened({ name: 'copy_file', status: 'error', error: 'copy failed on web2', output: 'Copied a.tgz\nweb2: No space left on device' });
    assert.match(copied, /copy failed on web2/, theme);
    assert.match(copied, /No space left on device/, `${theme}: the receipt stays`);
    const ended = wakeStepTrace({ id: 'j1', tag: 'command_result', state: 'timed_out', command: 'make', output: 'step one', error: '', exit_code: null, duration_ms: null });
    const body = completionRowHtml(ended, 'k', true, deps);
    assert.doesNotMatch(body, /timed_out/, `${theme}: the row already says "timed out"`);
  }
});

test('a row does not open to what its line says, nor to a preview its summary repeats', async () => {
  const { bodyText } = await import('../../static/chat/traces/results.js');
  assert.equal(bodyText({ name: 'propose_skill', preview: 'release-checklist' }, String), '');
  assert.equal(bodyText({ name: 'search_chats', preview: '31 of 90 messages matched', output: '31 of 90 messages matched', summary: 'group_by=model' }, String), '');
  assert.equal(bodyText({ name: 'spawn_subagent', description: 'Audit', preview: 'All good.', summary: 'All good. Two notes.' }, String), 'All good. Two notes.');
  assert.equal(bodyText({ name: 'glob', preview: 'still running' }, String), '');
  assert.equal(bodyText({ name: 'read_file', preview: 'one', output: 'one\ntwo' }, String), 'one\ntwo');
});

test('a Console or Tail todo row says what the call changed, naming a single todo', async () => {
  const list = (...statuses) => statuses.map((status, index) => ({ id: String(index + 1), content: `todo ${index + 1}`, status }));
  const first = { name: 'todo_write', todos: list('pending', 'pending', 'pending') };
  const second = { name: 'todo_write', todos: list('completed', 'in_progress', 'pending') };
  const third = { name: 'todo_write', todos: [...list('completed', 'completed'), { id: '4', content: 'todo 4', status: 'pending' }] };
  const orphan = { name: 'todo_write', todos: list('pending') };
  const deps = { messages: [{ tools: [first, { name: 'read_file' }] }, { tools: [second, third] }], normalizeTodos: (items) => items, shortToolText: String };
  const lines = {};
  for (const theme of ['console', 'tail']) {
    const { consoleResultLine } = (await import(`../../static/themes/${theme}/tool-results.js`)).create(deps);
    lines[theme] = [first, second, third, orphan].map((trace) => consoleResultLine(trace, {}));
  }
  assert.deepEqual(lines.console, ['Added 3 todos, 0/3 done', 'Finished “todo 1”, started “todo 2”, 1/3 done',
    'Added “todo 4”, finished “todo 2”, removed “todo 3”, 2/3 done', '1 todo, 0/1 done']);
  assert.deepEqual(lines.tail, ['0/3 done, added 3 todos', '1/3 done, finished “todo 1”, started “todo 2”',
    '2/3 done, added “todo 4”, finished “todo 2”, removed “todo 3”', '0/1 done']);
});

test('a Console tree row keeps an image body, which has no text to repeat its line', async () => {
  const { consoleLooseSame } = (await import('../../static/themes/console/tool-results.js')).create({});
  assert.equal(consoleLooseSame('<figure><button><img src="x" alt=""></button></figure>', 'PNG, 1 × 1'), false);
  assert.equal(consoleLooseSame('<pre>PNG, 1 × 1</pre>', 'PNG, 1 × 1'), true);
});

test('desktop agents table: what a subagent did, in words; how a finished one ended', async () => {
  const panels = (await import('../../static/themes/desktop/work-panels.js')).create({
    agentModelParts,
    agentLive: (status) => status === 'running', agentDurationSeconds: () => 30, ccAgentLastCall: () => '',
    agentStatusText: (row) => row.status, jobsFor: () => [], escapeHtml: String, agentIsStalled: () => false,
    agentResumeAvailable: () => false, formatActivityClock: (secs) => `${secs}s`, agentsRows: [],
  });
  const doing = (row) => /class="chat-agents-doing">([^<]*)</.exec(panels.agentRowHtml({ id: 'a', description: 'Audit', ...row }))?.[1];
  assert.equal(doing({ status: 'completed', tool_counts: { read_file: 6, grep: 2, glob: 1, search_replace: 1, todo_write: 4 } }), '6 files, 3 searches, 1 edit');
  assert.equal(doing({ status: 'completed', summary: 'Fixed the reconnect.\nDetails follow.', tool_counts: { read_file: 1 } }), 'Fixed the reconnect.');
  assert.equal(doing({ status: 'cancelled', tool_counts: { read_file: 1 } }), 'Stopped · 1 file');
  assert.equal(doing({ status: 'running', tool_counts: { web_search: 2 } }), 'Working · 2 web searches');
  assert.equal(doing({ status: 'running' }), 'Working');
});

test('a failed Console run_code drops its top-line error when opened and skips a duplicate Error row when a child failed', async () => {
  const { consoleCodeFold } = (await import('../../static/themes/console/tool-results.js')).create({
    codeRunParts: (trace) => ({ code: trace.code || '', result: trace.output || '', calls: [] }),
    escapeHtml: String,
    toolText: (s, n) => (s.length > n ? s.slice(0, n - 1) + '…' : s),
    ccNotRun: () => '',
    ccStartedOnly: () => false,
    toolBackground: () => false,
    stepOpenAt: () => false,
    toolPresentation: (trace) => ({ state: trace.status === 'error' ? 'error' : 'done', running: false, failed: trace.status === 'error', interrupted: false }),
    consoleCallHtml: (trace) => `<span>${trace.name}</span>`,
    consoleOnlyFold: () => null,
    ccExitMeaning: () => ({ isError: false }),
    shellExitCode: () => null,
    displayCommand: () => '',
    ccFailure: (trace) => ({ error: trace.error, output: trace.output || '' }),
    providerErrorLine: String,
    ccFlat: String,
    cleanToolOutput: (_t, s) => s,
    renderAnsi: String,
    highlightCode: (_lang, s) => s,
    consoleTruncationNote: () => '',
    shortToolPath: (p) => p,
    isSearchTool: () => false,
    searchCountFor: () => 0,
    consoleLineCount: () => 0,
    consoleMatchCount: () => 0,
    looksLikeDiff: () => false,
    consoleOutputText: (t) => t.output || t.error || '',
    shortToolText: String,
    executionState: () => 'completed',
    structuredToolHtml: () => null,
    consoleNumberedHtml: String,
    isCodeOutputTool: () => false,
    ccTokens: String,
    toolText: (s, n) => (s.length > n ? s.slice(0, n - 1) + '…' : s),
  });
  const base = { name: 'run_code', code: 'await edit()', error: 'search_replace a.py: old_string and new_string are identical; nothing changed', output: 'Error: identical\n  at line 1' };
  const failedPres = { state: 'error', running: false, failed: true, interrupted: false };
  const withFailedChild = consoleCodeFold(base, failedPres, [
    { key: 'c0', trace: { name: 'search_replace', path: 'a.py', status: 'error', error: 'identical', output: 'Error: identical' } },
  ], false, {}, 'k0');
  assert.equal(withFailedChild.status, '1 call old_string and new_string are identical');
  assert.equal(withFailedChild.openStatus, '1 call', 'a failed edit edited nothing');
  assert.doesNotMatch(withFailedChild.full, />Error<\/span>\(/);

  const live = (n) => consoleCodeFold({ name: 'run_code' }, { state: 'running', running: true, failed: false, interrupted: false },
    Array.from({ length: n }, (_, i) => ({ key: `c${i}`, trace: { name: 'grep', status: 'done' } })), true, {}, 'k').statusHtml;
  assert.equal(live(2), '<span class="chat-state">2 calls…</span>');
  assert.equal(live(0), '<span class="chat-state">0 calls…</span>');

  const grepMissing = consoleCodeFold(
    { ...base, error: 'Error: grep /tmp/fuse/c-1/js.log: /tmp/fuse/c-1/js.log: No such file or directory (exit 2)' },
    failedPres,
    [
      { key: 'c0', trace: { name: 'run_terminal_command', status: 'done', command: 'echo hi' } },
      { key: 'c1', trace: { name: 'grep', path: '/tmp/fuse/c-1/js.log', status: 'error', error: '/tmp/fuse/c-1/js.log: No such file or directory (exit 2)' } },
    ],
    false, {}, 'k2',
  );
  assert.equal(grepMissing.status, '2 calls: ran 1 shell command No such file or directory');
  assert.equal(grepMissing.openStatus, '2 calls: ran 1 shell command');

  const shFailed = consoleCodeFold(
    { ...base, error: 'Error: sh scripts/test.sh js: exited 1' },
    failedPres,
    [{ key: 'c0', trace: { name: 'run_terminal_command', status: 'error', command: 'scripts/test.sh js', exit_code: 1 } }],
    false, {}, 'k3',
  );
  assert.equal(shFailed.status, '1 call exit 1');

  const scriptOnly = consoleCodeFold({ ...base, error: 'line 1: SyntaxError: bad' }, failedPres, [], false, {}, 'k1');
  // The script's own error names itself and its line; opened, it quotes that line.
  assert.equal(scriptOnly.status, 'Script error on line 1: identical');
  // Opened, the line stays as it is: the error whole is in the source.
  assert.equal(scriptOnly.openStatus, undefined);
  assert.doesNotMatch(scriptOnly.full, />Error<\/span>\(/);
  assert.match(scriptOnly.full, /is-errline"><span class="chat-console-n">1<\/span>.*await edit\(\).*is-errnote">.*identical/);
});

test('a Console run_code that threw after its calls draws the error in its source, not among the calls', async () => {
  const { consoleCodeFold } = (await import('../../static/themes/console/tool-results.js')).create({
    codeRunParts: (trace) => ({ code: trace.code, result: trace.output, calls: [] }),
    escapeHtml: String, toolText: String, ccNotRun: () => '', ccStartedOnly: () => false, toolBackground: () => false,
    stepOpenAt: () => false, toolPresentation: () => ({ state: 'done', running: false, failed: false, interrupted: false }),
    consoleCallHtml: (trace) => `<span>${trace.name}</span>`, consoleOnlyFold: () => ({ status: 'ok', preview: '', full: '' }),
    ccExitMeaning: () => ({ isError: false }), shellExitCode: () => 0, displayCommand: (trace) => trace.command,
    highlightCode: (_lang, s) => s, consoleOutputText: () => '', structuredToolHtml: () => null, looksLikeDiff: () => false,
    renderAnsi: String, isCodeOutputTool: () => false, cleanToolOutput: (_t, s) => s, isSearchTool: () => false,
  });
  const fold = consoleCodeFold({
    name: 'run_code', kind: 'code_error', error: 'ReferenceError: ctx is not defined',
    code: 'await sh("git status");\nconst W = "/w";\n\nconst wctx = (p) => ctx(p);\nconst o = {\n  head: await wctx("a.py"),\n};',
    output: 'Error: ReferenceError: ctx is not defined\n    at wctx (line 4:21)\n    at line 6:15\n(a hint)\n' +
      'Calls that finished before the error (1):\n- run_terminal_command git status: done, exit 0',
  }, { state: 'error', running: false, failed: true, interrupted: false },
  [{ key: 'c0', trace: { name: 'run_terminal_command', status: 'done', command: 'git status' } }], false, {}, 'k');
  assert.equal(fold.status, '1 call: ran 1 shell command Script error on line 4');
  assert.equal(fold.openStatus, '1 call: ran 1 shell command');
  // The error has no row of its own: the source's line names it, and the source opens to it.
  const [tree, source] = fold.full.split('<div class="chat-console-codetree is-source">');
  assert.doesNotMatch(tree, /ctx is not defined/, 'the error is not a row among the calls');
  assert.match(source, /7 lines of JavaScript<\/span><span class="chat-console-codemeta chat-console-codeerr">error on line 4: ReferenceError: ctx is not defined</);
  assert.match(source, /is-errline">[^\n]*?const wctx = \(p\) => ctx\(p\);<\/span><\/div><div class="chat-console-nline is-ctx is-errnote">[^\n]*?ReferenceError: ctx is not defined</, 'what was thrown, under the line that threw it');
  assert.match(source, /head: await wctx\("a\.py"\),<\/span><\/div><div class="chat-console-nline is-ctx is-errnote is-quiet">[^\n]*?called from here</);
  assert.match(source, /\(a hint\)/);
  assert.doesNotMatch(source, /Calls that finished|at line 6/);
});

test('a Console tree command opens to itself, its output and how it failed: its line may cut any of them', async () => {
  const held = 'Not run: scripts/test.sh exited 1 earlier in this step';
  const { consoleTreeCall } = (await import('../../static/themes/console/tool-results.js')).create({
    toolPresentation: (trace) => ({ state: trace.status === 'error' ? 'error' : 'done', running: false, failed: trace.status === 'error', interrupted: false }),
    ccStartedOnly: () => false,
    consoleOnlyFold: (trace) => trace.status === 'error'
      ? { status: held, openStatus: held, preview: '', full: '', keep: true }
      : { status: 'ok', openStatus: 'ok', preview: '', full: '' },
    consoleCallHtml: (trace) => `<span>${trace.name}</span>`, displayCommand: (trace) => trace.command,
    escapeHtml: String, consoleOutputText: (trace) => trace.output || '', structuredToolHtml: () => null, looksLikeDiff: () => false,
    renderAnsi: String, isCodeOutputTool: () => false, isSearchTool: () => false,
  });
  const ok = consoleTreeCall({ name: 'run_terminal_command', status: 'done', command: 'ls', output: 'ok' }, false);
  assert.match(ok.body, /\$<\/span>ls</, 'a short command opens to itself too');
  assert.match(ok.body, /chat-console-stdout">ok</, 'and to its one line of output, though its line says it');
  const notRun = consoleTreeCall({ name: 'run_terminal_command', status: 'error', kind: 'not_run', command: 'git tag v1' }, false);
  assert.match(notRun.body, new RegExp(`\\$</span>git tag v1<.*is-error"><div class="chat-console-stdout">${held}<`));
});

test('an opened running Console command does not print its command twice', async () => {
  const { consoleOnlyFold } = (await import('../../static/themes/console/call-progress.js')).create({
    executionPending: () => false, toolBackground: () => false, ccLiveText: () => 'Running', ccFlat: (s) => String(s || '').trim(),
    ccShellHint: (trace) => `$ ${trace.command}`, cleanToolOutput: (_t, s) => s, ccClip: String,
    ccTimeoutNote: () => '(timeout: 10m)', escapeHtml: String,
  });
  const running = { running: true, failed: false, interrupted: false };
  const quiet = consoleOnlyFold({ name: 'run_terminal_command', description: 'Build', command: 'make release' }, running);
  assert.match(quiet.preview, /\$ make release.*\(timeout: 10m\)/, 'folded, the line under it is the command');
  assert.doesNotMatch(quiet.openPreview, /make release/, 'opened, the command above it is not repeated');
  assert.match(quiet.openPreview, /\(timeout: 10m\)/);
  const talking = consoleOnlyFold({ name: 'run_terminal_command', description: 'Build', command: 'make release', output: 'step 3/9' }, running);
  assert.equal(talking.openPreview, undefined, 'output of its own still follows the command');
});

test('Open keeps the arrow visible and the subagent target in its accessible label', async () => {
  for (const theme of ['console', 'tail', 'desktop']) {
    const { toolOpenHtml } = (await import(`../../static/themes/${theme}/tool-headers.js`)).create({ escapeHtml: String });
    assert.equal(
      toolOpenHtml('agent', 'a1'),
      '<button type="button" class="chat-step-open" data-open-agent="a1" aria-label="Open subagent">Open&nbsp;↗</button>',
    );
  }
});

