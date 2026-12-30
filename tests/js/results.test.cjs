// What a finished call says it gave back (static/chat/traces/results.js): one
// form for every view, for direct and scripted calls.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { listingName, resultHtml, resultText, skillTally } = require('../../static/chat/traces/results.js');
const { scriptCallCounts } = require('../../static/chat/traces/semantics.js');

const deps = {
  cleanToolOutput: (_trace, text) => text, ccBytes: (n) => `${n} bytes`,
  consoleLineCount: (trace) => String(trace.output).split('\n').filter((line) => line && !/^\(.*\)$/.test(line)).length,
  consoleMatchCount: (trace) => trace.output.split('\n').length,
};
const said = (trace) => [listingName(trace), resultText(trace, deps)];
const json = JSON.stringify;

test('a listing is named by what it lists and says how many, an empty one included', () => {
  const tools = (query, output) => ({ name: 'search_tools', query, preview: query, output });
  assert.deepEqual(said(tools('hosts', 'Hosts:\n- web1  linux\n- web2  linux')), ['Hosts', '2 hosts']);
  assert.deepEqual(said(tools('hosts', 'No SSH hosts connected.')), ['Hosts', '0 hosts']);
  assert.deepEqual(said(tools('skills', json({ skills: [{ slug: 'a' }], omitted: 21 }))), ['Skills', '22 skills'], 'the ones cut from the reply count too');
  assert.deepEqual(said(tools('skills', json({ skills: [] }))), ['Skills', '0 skills']);
  assert.deepEqual(said(tools('index', json({ index: [{}, {}] }))), ['Tools', '2 tools']);
  assert.deepEqual(said({ name: 'search_tools', preview: 'grep, glob', output: 'cut {' }), ['', '2 tools'], 'a cut result is counted by its names');
  assert.deepEqual(said({ name: 'search_models', query: '', preview: 'providers', output: json({ models: [], providers: [{}, {}] }) }), ['Providers', '2 providers']);
  assert.deepEqual(said({ name: 'search_models', query: 'x', preview: 'none', output: json({ models: [] }) }), ['', '0 models']);
  assert.deepEqual(said({ name: 'recall', title: 'index', output: '- a [user] — x\n- b [user] — y' }), ['Memories', '2 memories']);
  assert.deepEqual(said({ name: 'list_subagents', output: json({ live: [{ id: 'a', status: 'queued' }], finished: [{ id: 'b', status: 'completed' }, { id: 'c', status: 'cancelled' }] }) }),
    ['Agents', '1 queued, 1 finished, 1 stopped']);
});

test('a result is a count, never the action again', () => {
  const cases = [
    [{ name: 'read_file', output: 'one' }, '1 line'], [{ name: 'read_file', output: '(empty file)' }, '0 lines'],
    [{ name: 'grep', output: 'a.py:1:x\nb.py:2:x' }, '2 lines across 2 files'], [{ name: 'grep', output: '(no matches)' }, '0 matches'],
    [{ name: 'web_search', results: [], latency_ms: 300 }, '0 results'],
    [{ name: 'fetch_url', bytes: 0, http_status: 204 }, '0 bytes'], [{ name: 'fetch_url', bytes: 0, http_status: 304 }, '0 bytes (304)'],
    [{ name: 'recall', title: 'a', preview: 'Recalled 1 memory, 1 not found' }, '1 memory, 1 not found'],
    [{ name: 'load_skill', summary: 'Loaded 1 of 2 skills. Failed: x.' }, '1 of 2 skills, 1 failed'],
    [{ name: 'load_skill', summary: 'What it does.' }, '1 skill'],
    [{ name: 'propose_skill', preview: 'x' }, '1 draft'],
    [{ name: 'kill_command', preview: 'stop requested' }, 'stop requested'], [{ name: 'kill_command', preview: '' }, 'stopped'], [{ name: 'kill_subagent', preview: 'cancelled' }, 'stopped'],
    [{ name: 'kill_command', preview: 'already completed', exit_code: 0 }, 'already finished'],
    [{ name: 'kill_subagent', preview: 'already cancelled' }, 'already stopped'],
  ];
  for (const [trace, text] of cases) assert.equal(resultText(trace, deps), text, json(trace));
  assert.equal(skillTally([{ summary: 'Loaded 2 of 2 skills.' }, { summary: 'Loaded 1 of 2 skills. Failed: x.' }, { summary: 'What it is for' }]), '4 of 5 skills');
});

test('only how a call ended is drawn as a state, stopped and failed in their own tone', () => {
  const html = (text) => resultHtml(text, String);
  assert.equal(html('stopped'), '<span class="chat-state is-stopped">stopped</span>');
  assert.equal(html('timed out'), '<span class="chat-state is-failed">timed out</span>');
  assert.equal(html('running…, 2 events'), '<span class="chat-state">running…</span>, <b>2</b> events');
  assert.equal(html('already stopped'), '<span class="chat-state">already stopped</span>');
  assert.equal(html('stop requested'), '<span class="chat-state">stop requested</span>', 'asked for, not stopped yet');
  assert.equal(html('in background'), '<span class="chat-state">in background</span>');
  assert.equal(html('1 of 2 skills, 1 failed'), '<b>1</b> of <b>2</b> skills, <span class="chat-state is-failed">1 failed</span>');
  assert.equal(html('88 app/net.py'), '88 app/net.py', 'command output is left as it is');
});

test('a script counts what its calls did: no failed call, no hidden todo update, images apart', () => {
  const calls = [{ name: 'read_file' }, { name: 'read_file', image: {} }, { name: 'read_file', status: 'error' }].map((trace) => ({ trace }));
  const footer = [['read_file', 3], ['todo_write', 1]];
  assert.deepEqual(scriptCallCounts(footer, calls), [['read_file', 2], ['view_image', 1]]);
  assert.deepEqual(scriptCallCounts(footer, calls, (trace) => trace.status === 'error'), [['read_file', 1], ['view_image', 1]]);
  assert.deepEqual(scriptCallCounts([['search_tools', 2]], [{ trace: { name: 'search_tools', query: 'hosts' } }, { trace: { name: 'search_tools', query: 'skills' } }]), [['list_hosts', 1], ['list_skills', 1]]);
});

test('catalogHtml turns hosts, skills and tools into one aligned tree, closing on └ or the omitted row', async () => {
  const { catalogHtml } = await import('../../static/chat/traces/catalog.js');
  const { kvListHtml } = (await import('../../static/themes/console/tool-formatting.js')).create({ escapeHtml: String });
  const hosts = catalogHtml(null, kvListHtml, 'This chat is bound to web1 cwd=/srv/demo.\nHosts:\n- web1  connector qa@web1  agent  linux bash\n- web2  connector qa@web2  agent  linux bash');
  assert.match(hosts, /chat-kv-branch[^>]*>├<.*>web1<.*bound · qa@web1 · agent · linux bash/);
  assert.match(hosts, /chat-kv-branch[^>]*>└<.*>web2</);
  const skills = catalogHtml({ skills: [{ slug: 'debug', description: 'Find bugs.' }, { slug: 'verify', description: 'Run it.' }], omitted: 5 }, kvListHtml);
  assert.match(skills, /├<.*>debug<.*├<.*>verify<.*└<.*… \+5 more/);
});

test('shortError drops Error: prefixes and condenses verbose failures to a few words', () => {
  const { shortError } = require('../../static/chat/traces/results.js');
  assert.equal(shortError('Error: No such file or directory'), 'not found');
  assert.equal(shortError('Error: Exit code 2'), 'exit 2');
  assert.equal(shortError('old_string was not found in app/net.py'), 'old_string not found');
  assert.equal(shortError('This session cannot load the requested tools.'), 'not allowed');
  assert.equal(shortError("Unknown tool 'frobnicate'."), 'unknown tool');
  assert.equal(shortError('Not run: scripts/test.sh exited 1 earlier in this step'), 'not run');
  assert.equal(shortError('HTTP 404'), 'HTTP 404');
});
