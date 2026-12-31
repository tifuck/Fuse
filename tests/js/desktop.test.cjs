// Fuse Desktop shell logic (fuse-desktop/*.js): context menu, permission
// gate, site URL check, the post-update notice and GPU rendering state.
const test = require('node:test');
const assert = require('node:assert/strict');
const { contextMenuTemplate } = require('../../fuse-desktop/context-menu.js');
const { allowPermission } = require('../../fuse-desktop/permissions.js');
const { checkSiteUrl, isFuseHealth, serverOrigin } = require('../../fuse-desktop/site-url.js');
const { MAX_INSTALL_TRIES, launchNotice } = require('../../fuse-desktop/update-notice.js');
const { GPU_CRASH_LIMIT, GPU_CRASH_WINDOW_MS, countGpuCrash, gpuForcedOff, launchRendering, parseRendering } = require('../../fuse-desktop/rendering.js');

function fakeContents() {
  const calls = [];
  const wc = new Proxy({ session: { addWordToSpellCheckerDictionary: (w) => calls.push(['addWord', w]) } }, {
    get: (target, name) => (name in target ? target[name] : (...args) => calls.push([name, ...args])),
  });
  return { wc, calls };
}
const labels = (items) => items.map((item) => (item.type === 'separator' ? '-' : item.label));
const page = { x: 10, y: 20, linkURL: '', selectionText: '', isEditable: false, editFlags: {}, misspelledWord: '', dictionarySuggestions: [], mediaType: 'none' };

test('context menu: selection copies, nothing selected shows nothing', () => {
  const { wc, calls } = fakeContents();
  const items = contextMenuTemplate({ ...page, selectionText: 'some text' }, wc, {});
  assert.deepEqual(labels(items), ['Copy']);
  items[0].click();
  assert.deepEqual(calls, [['copy']]);
  assert.deepEqual(contextMenuTemplate({ ...page, selectionText: '  ' }, wc, {}), []);
});

test('context menu: text fields get the edit menu, enabled from their edit flags', () => {
  const { wc, calls } = fakeContents();
  const editFlags = { canUndo: false, canRedo: false, canCut: true, canCopy: true, canPaste: true, canSelectAll: true };
  const items = contextMenuTemplate({ ...page, isEditable: true, selectionText: 'x', editFlags }, wc, {});
  assert.deepEqual(labels(items), ['Undo', 'Redo', '-', 'Cut', 'Copy', 'Paste', '-', 'Select all']);
  assert.deepEqual(items.filter((item) => item.label).map((item) => item.enabled), [false, false, true, true, true, true]);
  items.find((item) => item.label === 'Paste').click();
  assert.deepEqual(calls, [['paste']]);
});

test('context menu: a chat terminal gets Copy, Paste and its own Select all', () => {
  const { wc, calls } = fakeContents();
  let all = 0;
  const items = contextMenuTemplate({ ...page, isEditable: true, editFlags: { canCopy: false, canPaste: true, canCut: true, canSelectAll: true } }, wc, { selectAllTerminal: () => { all += 1; } });
  assert.deepEqual(labels(items), ['Copy', 'Paste', '-', 'Select all']);
  assert.deepEqual(items.filter((item) => item.label).map((item) => item.enabled), [false, true, undefined]);
  items.at(-1).click();
  items[1].click();
  assert.deepEqual([all, calls], [1, [['paste']]]);
});

test('context menu: misspellings list suggestions first and can be learned', () => {
  const { wc, calls } = fakeContents();
  const items = contextMenuTemplate({ ...page, isEditable: true, misspelledWord: 'teh', dictionarySuggestions: ['the', 'ten'] }, wc, {});
  assert.deepEqual(labels(items).slice(0, 4), ['the', 'ten', 'Add to dictionary', '-']);
  items[0].click();
  items[2].click();
  assert.deepEqual(calls, [['replaceMisspelling', 'the'], ['addWord', 'teh']]);
});

test('context menu: only web links open or copy; images copy from the click point', () => {
  const opened = [];
  const copied = [];
  const io = { openExternal: (url) => opened.push(url), copyText: (text) => copied.push(text) };
  const { wc, calls } = fakeContents();
  const items = contextMenuTemplate({ ...page, linkURL: 'https://example.com/a' }, wc, io);
  assert.deepEqual(labels(items), ['Open in browser', 'Copy link']);
  items[0].click();
  items[1].click();
  assert.deepEqual([opened, copied], [['https://example.com/a'], ['https://example.com/a']]);
  assert.deepEqual(contextMenuTemplate({ ...page, linkURL: 'javascript:alert(1)' }, wc, io), []);
  const image = contextMenuTemplate({ ...page, mediaType: 'image', hasImageContents: true }, wc, io);
  assert.deepEqual(labels(image), ['Copy image']);
  image[0].click();
  assert.deepEqual(calls, [['copyImageAt', 10, 20]]);
});

test('permissions: the site\'s own top frame gets notifications, mic and clipboard write; nothing else', () => {
  const APP = 'https://fuse.example.com';
  const top = (extra) => ({ requestingUrl: `${APP}/chat`, isMainFrame: true, ...extra });
  assert.equal(allowPermission('notifications', top(), APP), true);
  assert.equal(allowPermission('media', top({ mediaTypes: ['audio'] }), APP), true);
  assert.equal(allowPermission('clipboard-sanitized-write', top(), APP), true);
  assert.equal(allowPermission('notifications', { requestingOrigin: APP, isMainFrame: true }, APP), true, 'check-handler form');
  assert.equal(allowPermission('media', top({ mediaTypes: ['audio', 'video'] }), APP), false, 'no camera');
  assert.equal(allowPermission('geolocation', top(), APP), false);
  assert.equal(allowPermission('clipboard-read', top(), APP), true, 'the terminal key bar pastes');
  assert.equal(allowPermission('clipboard-read', top({ isMainFrame: false }), APP), false, 'never an artifact frame');
  assert.equal(allowPermission('media', top({ isMainFrame: false, mediaTypes: ['audio'] }), APP), false, 'an artifact subframe is not the site');
  assert.equal(allowPermission('notifications', { requestingUrl: 'https://evil.example/', isMainFrame: true }, APP), false);
  assert.equal(allowPermission('notifications', { requestingOrigin: 'null' }, APP), false);
  assert.equal(allowPermission('notifications', undefined, APP), false);
  assert.equal(allowPermission('openExternal', top({ externalURL: 'mailto:a@b.c' }), APP), true);
  for (const url of ['ms-msdt:/id', 'file:///C:/x.exe', 'search-ms:query=x', 'smb://host/share', 'not a url']) {
    assert.equal(allowPermission('openExternal', top({ externalURL: url }), APP), false, url);
  }
  assert.equal(allowPermission('openExternal', top({ isMainFrame: false, externalURL: 'mailto:a@b.c' }), APP), false, 'not from an artifact frame');
  assert.equal(allowPermission('openExternal', { requestingUrl: 'https://evil.example/', externalURL: 'mailto:a@b.c' }, APP), false);
});

test('site URL must use HTTPS', () => {
  assert.equal(checkSiteUrl('https://fuse.example.com').origin, 'https://fuse.example.com');
  for (const value of ['fuse.example.com', '', undefined]) {
    assert.throws(() => checkSiteUrl(value), /is not a URL; use https:\/\/your-host/);
  }
  assert.throws(() => checkSiteUrl('file:///etc/passwd'), /must use https:\/\//);
  assert.throws(() => checkSiteUrl('http://fuse.example.com'), /must use https:\/\//);
});

test('connect page: a typed server becomes an origin, https by default', () => {
  assert.equal(serverOrigin(' fuse.example.com '), 'https://fuse.example.com');
  assert.equal(serverOrigin('https://fuse.example.com/chat?x=1'), 'https://fuse.example.com');
  assert.throws(() => serverOrigin('http://box:8088'), /must use https:\/\//);
  assert.throws(() => serverOrigin(''), /is not a URL/);
  assert.throws(() => serverOrigin('file:///etc/passwd'), /must use https:\/\//);
});

test('connect page: only a Fuse /v1/health answer counts as a Fuse server', () => {
  assert.equal(isFuseHealth({ ok: false, database: { ok: false }, background: { running: false } }), true);
  for (const body of [null, 'ok', { ok: true }, { status: 'ok', database: 'up' }]) assert.equal(isFuseHealth(body), false);
});

test('update notice: quiet on install, names versions after an update', () => {
  assert.deepEqual(launchNotice({}, '1.0.7', false), { state: { version: '1.0.7' }, toast: null });
  const legacy = launchNotice({}, '1.0.7', true);
  assert.deepEqual([legacy.toast.title, legacy.toast.msg, legacy.state], ['Fuse updated', 'Now on 1.0.7', { version: '1.0.7' }]);
  const updated = launchNotice({ version: '1.0.7', pending: { to: '1.0.8', tries: 1, installing: true } }, '1.0.8', true);
  assert.deepEqual([updated.toast.kind, updated.toast.msg, updated.state], ['ok', '1.0.7 → 1.0.8', { version: '1.0.8' }]);
  const waiting = { version: '1.0.7', pending: { to: '1.0.8', tries: 0 } };
  assert.deepEqual(launchNotice(waiting, '1.0.7', true), { state: waiting, toast: null }, 'a downloaded update is kept');
});

test('update notice: a failed install warns, counts the try, and the last one links the download', () => {
  const { state, toast } = launchNotice({ version: '1.0.7', pending: { to: '1.0.8', tries: 0, installing: true } }, '1.0.7', true);
  assert.deepEqual([toast.kind, toast.title], ['warn', "Fuse 1.0.8 didn't install"]);
  assert.deepEqual(state, { version: '1.0.7', pending: { to: '1.0.8', tries: 1 } });
  assert.equal(launchNotice(state, '1.0.7', true).toast, null, 'warned once per attempt');
  const last = launchNotice({ version: '1.0.7', pending: { to: '1.0.8', tries: MAX_INSTALL_TRIES - 1, installing: true } }, '1.0.7', true);
  assert.deepEqual([last.toast.kind, last.toast.href, last.state.pending.tries], ['err', '/download', MAX_INSTALL_TRIES]);
});

test('rendering: GPU on unless saved off; a missing or corrupt file is GPU on', () => {
  assert.deepEqual(parseRendering('{"gpu":false,"fellBack":true}'), { gpu: false, fellBack: true });
  assert.deepEqual(parseRendering('{"gpu":false}'), { gpu: false, fellBack: false });
  for (const text of ['', 'garbage', '{"gpu":', 'null', '{}']) assert.deepEqual(parseRendering(text), { gpu: true, fellBack: false }, text);
});

test('rendering: FUSE_DISABLE_GPU=1 or --disable-gpu turns the GPU off for the launch', () => {
  const none = () => false;
  assert.equal(gpuForcedOff({}, none), false);
  assert.equal(gpuForcedOff({ FUSE_DISABLE_GPU: '1' }, none), true);
  assert.equal(gpuForcedOff({ FUSE_DISABLE_GPU: '0' }, none), false);
  assert.equal(gpuForcedOff({}, (name) => name === 'disable-gpu'), true);
});

test('rendering: GPU crashes within the window fall back; clean exits and other processes do not count', () => {
  const gpu = { type: 'GPU', reason: 'crashed' };
  let crashes = [];
  for (const details of [{ type: 'GPU', reason: 'clean-exit' }, { type: 'Utility', reason: 'crashed' }]) {
    const counted = countGpuCrash(crashes, details, 1000);
    assert.deepEqual(counted, { crashes, fallBack: false }, details.type + ' ' + details.reason);
  }
  for (let i = 1; i < GPU_CRASH_LIMIT; i++) {
    const counted = countGpuCrash(crashes, i === 1 ? gpu : { type: 'GPU', reason: 'killed' }, i * 1000);
    assert.equal(counted.fallBack, false);
    crashes = counted.crashes;
  }
  assert.equal(countGpuCrash(crashes, gpu, GPU_CRASH_LIMIT * 1000).fallBack, true);
  const later = countGpuCrash(crashes, gpu, 1000 + GPU_CRASH_WINDOW_MS);
  assert.deepEqual([later.fallBack, later.crashes.length], [false, GPU_CRASH_LIMIT - 1], 'the oldest crash aged out');
});

test('rendering: the fallback notice shows once', () => {
  const first = launchRendering({ gpu: false, fellBack: true });
  assert.deepEqual(first, { state: { gpu: false, fellBack: false }, notice: true });
  assert.equal(launchRendering(first.state).notice, false);
  assert.equal(launchRendering({ gpu: true, fellBack: false }).notice, false);
  assert.equal(launchRendering({ gpu: false, fellBack: false }).notice, false, 'turned off by hand');
});

test('a script row splits what the model got from its source and counts its calls', async () => {
  for (const view of ['console', 'tail', 'desktop']) {
    const { codeRunParts } = (await import(`../../static/themes/${view}/tool-formatting.js`)).create({});
    const now = codeRunParts({ output: '17\n[Fuse: 41 calls: glob×1, read_file×40]', code: 'return 17;' });
    assert.deepEqual(now, { result: '17', code: 'return 17;', calls: [['glob', 1], ['read_file', 40]] }, view);
    const one = codeRunParts({ output: 'M a\n[Fuse: 1 call: run_terminal_command×1]', code: 'return 1;' });
    assert.deepEqual(one.calls, [['run_terminal_command', 1]], `${view}: one call reads "1 call"`);
    const before = codeRunParts({ output: 'ok\n[Fuse: 1 calls: grep×1]\n[Fuse: 1 calls were still running when the code ended and were stopped; await every call.]\n\nawait grep("x");\n\nreturn "ok";' });
    assert.deepEqual(before, { result: 'ok', code: 'await grep("x");\n\nreturn "ok";', calls: [['grep', 1]] }, `${view}: a row saved with its source in the output`);
    const failed = codeRunParts({ status: 'error', output: 'Error: line 1: SyntaxError\nNo tool calls finished before the error.\n\nreturn (;' });
    assert.deepEqual(failed, { result: 'Error: line 1: SyntaxError\nNo tool calls finished before the error.', code: 'return (;', calls: [] }, view);
    const page = codeRunParts({ output: '3\n[Fuse: 2 calls: grep×2]\n[Fuse: 1 call: read_result×1]', code: 'return await read_result("r1");' });
    assert.deepEqual(page, { result: '3\n[Fuse: 2 calls: grep×2]', code: 'return await read_result("r1");', calls: [['read_result', 1]] },
      `${view}: a kept page holding an earlier run's calls line counts this run's`);
    const parts = codeRunParts({ output: '<result>\n17\n</result>\n<console>\nhi\n</console>\n[Fuse: 1 call: grep×1]', code: '17' });
    assert.equal(parts.result, '17\n[console]\nhi', `${view}: the value and console parts read as text`);
    const { consoleLineCount } = (await import(`../../static/themes/${view}/tool-formatting.js`)).create({ looksLikeDiff: () => false });
    assert.equal(consoleLineCount({ name: 'read_file', output: 'a\nb\nc', truncated: true, output_lines: 2000 }), 2000,
      `${view}: a read whose stored text was cut counts all it read`);
  }
});

test('desktop: a summary line keeps its key while an earlier parallel call still runs', async () => {
  const { consoleActivityRows } = (await import('../../static/themes/desktop/activity-groups.js')).create({
    consoleFreezeThoughtTimes: () => ({}),
    assistantSegments: () => [],
    runPhase: () => 'tools',
    showThinking: true,
    toolPresentation: (trace) => ({ running: trace.status === 'running', state: trace.status, interrupted: false }),
    toolBackground: () => false,
    ccToolClass: () => ({ kind: 'read' }),
    toolKey: (trace) => 'tool-' + trace.id,
    tracesSig: (traces) => traces.map((trace) => trace.id + trace.status).join(),
  });
  const entries = (a) => [
    { type: 'tool', index: 0, trace: { id: 'a', name: 'read_file', status: a } },
    { type: 'tool', index: 1, trace: { id: 'b', name: 'read_file', status: 'done' } },
  ];
  const running = consoleActivityRows(entries('running'), {}, true);
  const settled = consoleActivityRows(entries('done'), {}, true);
  assert.deepEqual(running[0].rows.map((row) => row.key), ['tool-b']);
  assert.equal(running[0].key, 'cgroup-tool-a');
  assert.equal(settled[0].key, 'cgroup-tool-a');
});

test('skills loaded together are one row; a skill file load stays apart', async () => {
  const entries = [
    { type: 'tool', index: 0, trace: { id: 'a', name: 'load_skill', status: 'done', preview: 'caveman', summary: 'Terse voice.' } },
    { type: 'tool', index: 1, trace: { id: 'b', name: 'load_skill', status: 'done', preview: 'ponytail', summary: 'Laziest fix.' } },
    { type: 'tool', index: 2, trace: { id: 'c', name: 'load_skill', status: 'done', preview: 'ponytail', path: 'notes.md' } },
  ];
  const deps = {
    consoleFreezeThoughtTimes: () => ({}),
    assistantSegments: () => [],
    runPhase: () => 'tools',
    showThinking: true,
    toolPresentation: (trace) => ({ running: false, failed: false, interrupted: false, state: trace.status }),
    toolBackground: () => false,
    ccStartedOnly: () => false,
    ccToolClass: () => null,
    toolKey: (trace) => 'tool-' + trace.id,
    tracesSig: (traces) => traces.map((trace) => trace.id + trace.status).join(),
    escapeHtml: (text) => String(text),
    ccFlat: (text) => String(text || '').trim(),
    toolHeadHtml: ({ line }) => line,
    toolIcon: () => '',
    consoleCallState: (trace, presentation) => presentation.state,
    STEP_ICONS: {},
    stepOpenAt: () => false,
    toolStepHtml: () => '',
    consoleResultLine: (trace) => trace.summary,
    consoleStatusHtml: (text) => text,
  };
  const desktop = (await import('../../static/themes/desktop/activity-groups.js')).create(deps).consoleActivityRows(entries, {}, false);
  assert.deepEqual(desktop[0].rows.map((row) => row.key), ['tool-a:skills', 'tool-c']);
  const consoleRows = (await import('../../static/themes/console/activity-groups.js')).create(deps).consoleActivityRows(entries, {}, false);
  assert.deepEqual(consoleRows.map((row) => row.key), ['skills-tool-a', 'tool-c']);
  const html = consoleRows[0].html();
  assert.ok(html.includes('>2 skills<') && html.includes('>caveman</b>') && html.includes('Laziest fix.'));
  const tailRows = (await import('../../static/themes/tail/activity-groups.js')).create(deps).consoleActivityRows(entries, {}, false);
  assert.deepEqual(tailRows.map((row) => row.key), ['skills-tool-a', 'tool-a', 'tool-b', 'tool-c']);
});

test('console: every spawn has one line, one that started nothing reads failed', async () => {
  const deps = {
    toolPresentation: (trace) => ({ running: false, failed: trace.status === 'error', interrupted: false, state: trace.status }),
    toolBackground: () => false,
    agentSubject: (trace) => trace.description || '',
    providerErrorLine: (text) => text,
    ccFlat: (text) => String(text || '').trim(),
    ccClip: (text) => text,
    ccDuration: (ms) => Math.round(ms / 1000) + 's',
    ccTokens: (n) => String(n),
    escapeHtml: (text) => String(text),
    agentModelParts: (trace) => trace.model ? { provider: 'zai', name: 'GLM 5.4' } : null,
    consoleCallState: (trace, presentation) => presentation.state,
    toolHeadHtml: ({ line }) => line,
    toolIcon: () => '',
    consoleStatusHtml: (text) => text,
  };
  const agents = [
    { key: 'a', entry: { trace: { name: 'spawn_subagent', status: 'running', child_id: 'c1', description: 'Map', model: 'zai/glm-5.4', agent_work_ms: 2000 } } },
    { key: 'b', entry: { trace: { name: 'spawn_subagent', status: 'error', error: 'prompt is required' } } },
    { key: 'c', entry: { trace: { name: 'spawn_subagent', status: 'error', error: 'prompt is required' } } },
  ];
  const { ccAgentsGroupHtml } = (await import('../../static/themes/console/call-progress.js')).create(deps);
  const html = ccAgentsGroupHtml(agents, false);
  assert.ok(html.includes('>Agent<') && html.includes('>1 started, <') && html.includes('2 could not start'));
  // Only the agents strip names the model and shows the clock.
  assert.ok(html.includes('>started<') && !html.includes('data-cc-clock') && !html.includes('2s'));
  assert.doesNotMatch(html, /zai|glm/i);
  const steer = ccAgentsGroupHtml([{ key: 'd', entry: { trace: { ...agents[0].entry.trace, steered: true } } }], true, {});
  assert.ok(steer.includes('>1 steered<') && steer.includes('>steered<'));
  assert.doesNotMatch(steer, /resumed|zai|glm/i);
  assert.equal((html.match(/<li class="chat-console-agent[ "]/g) || []).length, 3);
  assert.equal((html.match(/>failed</g) || []).length, 2);
  assert.doesNotMatch(html, />[^<]*prompt is required/);
  assert.doesNotMatch(html, /\d calls|×/);
  assert.ok(ccAgentsGroupHtml(agents.slice(1), false, {}).includes('>2 could not start<'));
  // The larger count comes first; a tie reads started first.
  const mix = (...resumed) => ccAgentsGroupHtml(resumed.map((on, i) => ({ key: 'm' + i,
    entry: { trace: { name: 'spawn_subagent', status: 'done', child_id: 'c' + i, resumed: on } } })), false, {});
  assert.ok(mix(false, true, false).includes('>2 started, 1 resumed<'));
  assert.ok(mix(true, false, true).includes('>2 resumed, 1 started<'));
  assert.ok(mix(true, false).includes('>1 started, 1 resumed<'));
  assert.ok(mix(true).includes('>1 resumed<'));
});

test('desktop: the Finished divider follows the family, not the row', async () => {
  const rows = [
    { id: 'p', status: 'running' },
    { id: 'c', status: 'completed', parent_run_id: 'p' },
    { id: 'f', status: 'completed' },
  ];
  const panels = (await import('../../static/themes/desktop/work-panels.js')).create({
    agentModelParts: require('../../static/chat/agents/live.js').agentModelParts,
    agentsRows: rows,
    agentLive: (status) => status === 'running',
    mainRowCells: () => ({ ctx: '', time: '' }),
    escapeHtml: (text) => String(text),
    agentDurationSeconds: () => 0,
    agentStatusText: () => '',
    ccAgentLastCall: () => '',
    jobsFor: () => [],
    agentResumeAvailable: () => false,
    agentIsStalled: () => false,
    formatActivityClock: (secs) => String(secs),
  });
  panels.agentMainRowHtml({ state: 'idle', live: 1, selected: false, total: 3, expanded: true });
  const labelled = rows.map((row) => panels.agentRowHtml(row).includes('dk-ar-sec is-finished'));
  assert.deepEqual(labelled, [false, false, true]);
});
