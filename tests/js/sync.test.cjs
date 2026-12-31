// Sync and turn state machines (static/chat/sync/**, transcript/paint.js,
// turns/**) with stub collaborators: stale snapshots, gap replay, live
// progress, the compacted view, the queue across tabs, and send outcomes.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { S } = require('../../static/chat/state.js');
const { createApply } = require('../../static/chat/sync/apply.js');
const { createStream, ensureArchive, sendThreadView } = require('../../static/chat/sync/stream.js');
const { createPersist } = require('../../static/chat/sync/persist.js');
const { createPaint, drawUser } = require('../../static/chat/transcript/paint.js');
const { createQueue } = require('../../static/chat/turns/queue.js');
const { createSend } = require('../../static/chat/turns/send.js');
const { createRender, longestRun } = require('../../static/chat/sidebar/render.js');
const { runIsActive } = require('../../static/chat/traces/semantics.js');
const { readQueue, writeQueueItem, pendingQueueDeletes } = require('../../static/chat/turns/queue-store.js');
const { createThreads } = require('../../static/chat/sidebar/threads.js');
const { createUndo } = require('../../static/chat/sidebar/undo.js');
const { createMerge } = require('../../static/chat/traces/merge.js');
const { createSpinners } = require('../../static/chat/sidebar/spinners.js');
const { createProjects } = require('../../static/chat/sidebar/projects.js');
const { changeRows } = require('../../static/chat/sync/notices.js');
const { createNet } = require('../../static/chat/net.js');
const { createSnapshotCache } = require('../../static/chat/snapshots.js');
const { createView } = require('../../static/chat/agents/view.js');
const { createJobs } = require('../../static/chat/agents/jobs.js');
const { createLive } = require('../../static/chat/agents/live.js');
const { createStatus } = require('../../static/chat/sync/status.js');
const { createQueue: createPermQueue } = require('../../static/chat/perms/queue.js');

const noop = () => {};
const stub = (named = {}) => new Proxy(named, { get: (t, k) => (k in t ? t[k] : k === 'then' ? undefined : noop) });
function storage() {
  const map = new Map();
  return { get length() { return map.size; }, key: (i) => [...map.keys()][i] ?? null, getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => map.set(k, String(v)), removeItem: (k) => map.delete(k), clear: () => map.clear() };
}
global.localStorage = storage();
global.sessionStorage = storage();
// Timers never fire: nothing here waits on real time.
global.window = { setTimeout: () => 0, clearTimeout: noop };
global.location = { href: 'https://fuse.test/chat', protocol: 'https:' };
Object.defineProperty(globalThis, 'navigator', { value: { onLine: true }, configurable: true });
// state.js installs this accessor only in a browser (initState).
Object.defineProperty(S, 'pendingTurn', {
  configurable: true,
  get: () => S.pendingTurns.get(String(S.currentId)) || null,
  set: (value) => { if (value) S.pendingTurns.set(String(value.id), value); else S.pendingTurns.delete(String(S.currentId)); },
});
const tick = () => new Promise((resolve) => setImmediate(resolve));
const article = (id) => ({ dataset: { messageId: id }, querySelector: () => null });
const COLLABORATORS = ['agents', 'artifacts', 'composer', 'context', 'net', 'notices', 'panels', 'perms', 'persist', 'picker', 'secrets', 'sidebar', 'status', 'transcript', 'turns', 'ui'];
const deps = (named) => Object.assign(Object.fromEntries(COLLABORATORS.map((k) => [k, stub()])), { traces: stub({ runIsActive }) }, named);

function baseState(overrides = {}) {
  Object.assign(S, {
    currentId: 't', generation: 1, navigation: 0, transcriptDirty: false, dirty: false, settingsDirty: false,
    streaming: false, sending: false, loading: false, partialTranscript: false, historyTail: null,
    stoppingRunId: '', serverRevision: 3, viewCursor: 0, threadWatermark: 0,
    cursor: 0, replayedThrough: 0, gapReplayFrom: 0, activeRun: null, messages: [], contextCut: null,
    completedJobs: new Map(), agentLifecycle: new Map(), agentLifecycleEpoch: 0, modelsById: new Map(), modelId: 'offline',
    pendingTurns: new Map(), queuedTurns: [], acceptedQueueCommands: new Set(), sendNowRuns: new Set(),
    locallyStoppedRuns: new Set(), queueEl: null, queueListEl: null, historyQuery: '', searchThreads: [],
    searchArchived: [], searchActiveQuery: '', searchGen: 0, renameSaving: null, agentsRows: [], agentsOpen: false,
    agentViewId: '', SLASH_COMMANDS: [], syncState: undefined, sendingThread: '', sendRaced: false, serverRunning: new Map(),
  }, overrides);
  S.log = { children: S.messages.map((msg) => article(msg.id)), childElementCount: S.messages.length, appendChild: noop };
}

function makeApply(calls = {}) {
  const paint = createPaint({ traces: stub({ runIsActive }) });
  return createApply(deps({
    transcript: stub({ captureThreadViewport: () => ({}), visibleRecaps: () => [], viewMessages: paint.viewMessages, paint: () => { calls.paint = (calls.paint || 0) + 1; },
      syncAssistant: () => { calls.update = (calls.update || 0) + 1; } }),
    ui: stub({ updateAssistant: () => { calls.update = (calls.update || 0) + 1; } }),
  }));
}

function makeStream(calls, apply = {}, extra = {}) {
  return createStream(deps({
    apply: stub({ reconcileThread: async () => { calls.reconcile = (calls.reconcile || 0) + 1; }, ...apply }),
    status: stub({ notifyTurnDone: () => { calls.notify = (calls.notify || 0) + 1; } }),
    sidebar: stub({ queueSearch: () => { calls.search = (calls.search || 0) + 1; }, threadById: () => null,
      resetSearchLists: createRender(stub()).resetSearchLists }),
    net: stub({ isLive: () => true }),
    transcript: stub({ captureThreadViewport: () => ({}) }),
    traces: stub({ runIsActive, articleFor: () => null }),
    persist: stub({ flushSave: async () => {} }),
    ...extra,
  }));
}

test('a snapshot older than the applied patches keeps the newer live reply', () => {
  const live = { id: 'm', role: 'assistant', content: 'Hello world, streamed', reasoning: '', tools: [], segments: [] };
  baseState({
    messages: [{ id: 'u', role: 'user', content: 'Hi' }, live], streaming: true, viewCursor: 50, threadWatermark: 50,
    activeRun: { id: 'r', message_id: 'm', status: 'running', activity: { phase: 'tools', tool_id: 'x' } },
  });
  const apply = makeApply();
  const snapshot = (cursor, content) => ({
    id: 't', revision: 3, event_cursor: cursor, thread_cursor: cursor, run: { id: 'r', message_id: 'm', status: 'queued' },
    messages: [{ id: 'u', role: 'user', content: 'Hi' }, { id: 'm', role: 'assistant', content, reasoning: '', tools: [], segments: [] }],
  });
  apply.acceptThread(snapshot(40, 'Hello'));
  assert.equal(S.messages[1], live);
  assert.equal(S.messages[1].content, 'Hello world, streamed', 'not rolled back');
  assert.equal(S.viewCursor, 50);
  assert.equal(S.threadWatermark, 50);
  assert.equal(S.activeRun.status, 'running', 'progress already moved the run out of queued');
  assert.equal(S.activeRun.activity.phase, 'tools');
  apply.acceptThread(snapshot(60, 'Hello world, streamed and newer'));
  assert.equal(S.messages[1].content, 'Hello world, streamed and newer', 'a newer snapshot wins');
  assert.equal(S.viewCursor, 60);
});

test('a reconcile issued before a send lands after its reply and is dropped', async () => {
  baseState({ messages: [{ id: 'u', role: 'user', content: 'Hi' }], loadEpoch: 0 });
  let reply;
  const apply = createApply(deps({
    net: stub({ api: () => new Promise((resolve) => { reply = resolve; }), unpackThread: (data) => data, queuedParam: () => '' }),
    transcript: stub({ captureThreadViewport: () => ({}), visibleRecaps: () => [], viewMessages: () => S.messages }),
    ui: stub({ renderUser: () => ({ dataset: {} }), renderAssistant: () => ({ dataset: {} }) }),
  }));
  const reconciling = apply.reconcileThread();
  apply.acceptThread({ id: 't', revision: 4, event_cursor: 20, run: { id: 'r', message_id: 'm', status: 'running' },
    messages: [{ id: 'u', role: 'user', content: 'Hi' }, { id: 'u2', role: 'user', content: 'Next' }, { id: 'm', role: 'assistant', content: '' }] });
  reply({ id: 't', revision: 3, event_cursor: 10, run: null, messages: [{ id: 'u', role: 'user', content: 'Hi' }] });
  await reconciling;
  assert.deepEqual(S.messages.map((msg) => msg.id), ['u', 'u2', 'm']);
  assert.equal(S.activeRun.id, 'r');
  assert.equal(S.viewCursor, 20);
});

test('a snapshot clears fields the server left out, but the live reply keeps what it streamed', () => {
  const user = { id: 'u', role: 'user', content: 'Hi', attachments: [{ id: 'f', name: 'a.txt', kind: 'text', data: 'x' }] };
  baseState({ messages: [user, { id: 'm', role: 'assistant', content: 'Hel', usage: { output_tokens: 3 }, tools: [] }],
    activeRun: { id: 'r', message_id: 'm', status: 'running' } });
  makeApply().acceptThread({ id: 't', revision: 4, event_cursor: 9, run: { id: 'r', message_id: 'm', status: 'running' },
    messages: [{ id: 'u', role: 'user', content: 'Hi' }, { id: 'm', role: 'assistant', content: 'Hello' }] });
  assert.equal(S.messages[0], user, 'the message object is kept');
  assert.equal('attachments' in S.messages[0], false, 'a removed attachment does not come back');
  assert.deepEqual(S.messages[1].usage, { output_tokens: 3 });
});

test('the compacted view: rows after the cut under the summary, and a full repaint on switch', () => {
  const rows = [{ id: 'u1', role: 'user', content: 'old' }, { id: 'a1', role: 'assistant', content: 'old reply' },
    { id: 'u2', role: 'user', content: 'Hi' }, { id: 'a2', role: 'assistant', content: 'Hello' }];
  const { viewMessages } = createPaint({ traces: stub({ runIsActive }) });
  baseState({ messages: rows, contextCut: { id: 'a1', include: false, summary: 'Earlier work' } });
  const shown = viewMessages();
  assert.deepEqual(shown.map((msg) => msg.id), ['compaction:a1', 'u2', 'a2']);
  assert.equal(shown[0].summary, 'Earlier work');
  assert.equal(shown[1], rows[2], 'rows are the transcript objects');
  S.contextCut = { id: 'a1', include: true, summary: '' };
  assert.deepEqual(viewMessages().map((msg) => msg.id), ['a1', 'u2', 'a2'], 'a mid-turn cut keeps its own marker');
  S.contextCut = { id: 'gone', include: false, summary: 'x' };
  assert.equal(viewMessages(), rows, 'an unknown boundary falls back to the whole transcript');

  const two = () => [{ id: 'u', role: 'user', content: 'Hi' }, { id: 'a', role: 'assistant', content: 'Done', tools: [] }];
  const snapshot = (extra) => ({ id: 't', revision: 4, event_cursor: 9, run: null, messages: two(), ...extra });
  baseState({ messages: two() });
  let calls = {};
  makeApply(calls).acceptThread(snapshot({}));
  assert.deepEqual(calls, { update: 1 }, 'unchanged ids patch in place');
  baseState({ messages: two() });
  calls = {};
  makeApply(calls).acceptThread(snapshot({ context_cut: { id: 'u', include: false, summary: 'Earlier work' } }));
  assert.deepEqual(calls, { paint: 1 }, 'the compacted view replaces the transcript');
});

test('a snapshot redraws a settled reply only when it, or what is drawn around it, changed', () => {
  const drawn = [];
  const shell = (msg) => ({ dataset: { messageId: msg.id || '' }, hasAttribute: () => false, querySelector: () => null });
  const ui = stub({
    updateAssistant: (el, msg) => { drawn.push(msg.id); el._message = msg; el._paintKey = null; return true; },
    visibleAssistantError: (msg) => (msg.error && !S.messages.slice(S.messages.indexOf(msg) + 1).some((row) => row.role === 'user') ? msg.error : ''),
    renderUser: shell, renderAssistant: shell,
  });
  const job = { id: 'c', name: 'run_terminal_command', status: 'running', command_id: 'j' };
  let finishJob = false;
  let signed = 0;
  const traces = stub({ runIsActive, tracesSig: (tools) => { signed += 1; return JSON.stringify(tools || []); }, executionPending: () => false,
    reconcileBgTraces: () => { if (finishJob) S.messages[3].tools[0].status = 'done'; } });
  const paint = createPaint({ traces, ui });
  const apply = createApply(deps({ ui, traces, transcript: stub({ captureThreadViewport: () => ({}), visibleRecaps: () => [],
    viewMessages: paint.viewMessages, syncAssistant: paint.syncAssistant }) }));
  const rows = () => [{ id: 'u1', role: 'user', content: 'one' }, { id: 'a1', role: 'assistant', content: 'first', error: 'boom' },
    { id: 'a2', role: 'assistant', content: 'second', tools: [{ id: 'r', name: 'read_file', status: 'done' }] },
    { id: 'a3', role: 'assistant', content: 'third', tools: [{ ...job }] }, { id: 'a4', role: 'assistant', content: 'newest' }];
  const snapshot = (messages, revision) => ({ id: 't', revision, event_cursor: 9, run: null, messages });
  baseState({ messages: rows() });
  S.log.children = S.messages.map(shell);
  S.messages.forEach((msg, i) => msg.role === 'assistant' && paint.syncAssistant(S.log.children[i], msg, false));
  S.log = { children: S.log.children, childElementCount: S.messages.length, appendChild: (el) => S.log.children.push(el) };

  drawn.length = 0;
  signed = 0;
  apply.acceptThread(snapshot(rows(), 4));
  assert.deepEqual(drawn, ['a4'], 'the same rows again: only the newest reply, which is never trusted');
  assert.equal(signed, 1, 'only the reply with a pending call is signed again');

  drawn.length = 0;
  const edited = rows();
  edited[2].content = 'second, edited elsewhere';
  apply.acceptThread(snapshot(edited, 5));
  assert.deepEqual(drawn, ['a2', 'a4'], 'a reply another device changed');

  drawn.length = 0;
  finishJob = true;
  apply.acceptThread(snapshot([...S.messages], 6));
  assert.deepEqual(drawn, ['a3', 'a4'], 'a pending call the snapshot left as it was, settled in place');

  drawn.length = 0;
  apply.acceptThread(snapshot([...S.messages, { id: 'u5', role: 'user', content: 'next' }, { id: 'a5', role: 'assistant', content: '' }], 7));
  assert.deepEqual(drawn, ['a1', 'a4'], 'a turn\'s reply: the answered error and the reply that is no longer the newest');
});

test('leaving the chat aborts its thread read; a send in the same chat does not', async () => {
  baseState({ loadEpoch: 0 });
  let signal;
  const apply = createApply(deps({ net: stub({ unpackThread: (data) => data, queuedParam: () => '', api: (path, opts) => new Promise((resolve, reject) => {
    signal = opts.signal;
    signal.addEventListener('abort', () => reject(signal.reason));
  }) }) }));
  const read = apply.reconcileThread();
  S.navigation += 1;
  assert.equal(signal.aborted, false);
  S.generation += 1;
  assert.equal(signal.aborted, true);
  assert.equal(await read, undefined, 'the dropped read settles quietly');
});

test('run progress lands on the live message; only live progress drives the artifact pane', async () => {
  const live = { id: 'm', role: 'assistant', content: '', tools: [] };
  baseState({ messages: [{ id: 'u', role: 'user', content: 'Hi' }, live], cursor: 10, viewCursor: 10,
    activeRun: { id: 'r', message_id: 'm', status: 'running' } });
  const built = [];
  const apply = createApply(deps({
    traces: stub({ runIsActive, mergeToolEvent: (prior, event, status) => ({ ...prior, ...event, status }) }),
    artifacts: stub({ startArtifactBuild: (event) => built.push(event.id) }),
  }));
  const stream = makeStream({}, { applyProgressPayload: apply.applyProgressPayload });
  const progress = (id, tool) => ({ id, type: 'run.progress', thread_id: 't', payload: { run_id: 'r', message_id: 'm',
    events: [{ fuse: { event: 'tool', id: tool, name: 'create_artifact', status: 'running' } }] } });
  S.syncState = 'connecting';
  await stream.receiveEvent(progress(11, 'replayed'));
  S.syncState = 'live';
  await stream.receiveEvent(progress(12, 'live'));
  assert.deepEqual(built, ['live']);
  assert.deepEqual(live.tools.map((tool) => tool.id), ['replayed', 'live'], 'both update the transcript');
  assert.deepEqual([S.viewCursor, S.cursor], [12, 12]);
});

test('a progress update that had to refetch keeps the snapshot\'s newer cursors', async () => {
  baseState({ messages: [{ id: 'm', role: 'assistant', content: '' }], cursor: 10, viewCursor: 10, threadWatermark: 10,
    activeRun: { id: 'r', message_id: 'm', status: 'running' } });
  const calls = {};
  const stream = makeStream(calls, { applyProgressPayload: noop,
    reconcileThread: async () => { calls.reconcile = 1; S.viewCursor = 20; S.threadWatermark = 20; } });
  await stream.receiveEvent({ id: 11, type: 'run.progress', thread_id: 't', payload: { run_id: 'r', message_id: 'm', updates: [{ id: 'gone' }] } });
  assert.equal(calls.reconcile, 1);
  assert.deepEqual([S.viewCursor, S.threadWatermark, S.cursor], [20, 20, 11]);
});

test('a turn still being sent from this view takes its run events from its reply, not a read', async () => {
  baseState({ messages: [{ id: 'u', role: 'user', content: 'Hi' }], cursor: 10, viewCursor: 10, sendingThread: 't' });
  const calls = {};
  const stream = makeStream(calls);
  await stream.receiveEvent({ id: 11, type: 'thread.updated', thread_id: 't', payload: { id: 't', revision: 4 } });
  await stream.receiveEvent({ id: 12, type: 'run.started', thread_id: 't', payload: { run_id: 'r', message_id: 'm' } });
  assert.equal(calls.reconcile, undefined);
  assert.equal(S.sendRaced, true, 'the send replays them once its reply lands');
  assert.equal(S.cursor, 12);
  S.sendingThread = '';
  await stream.receiveEvent({ id: 13, type: 'run.started', thread_id: 't', payload: { run_id: 'r2', message_id: 'm2' } });
  assert.equal(calls.reconcile, 1, 'with no send in flight the chat is read');
});

test('a compaction in flight follows the server: its start and end, and an unchanged read', async () => {
  baseState({ cursor: 10, viewCursor: 10, compacting: false, loadEpoch: 0 });
  const calls = {};
  const stream = makeStream(calls, {}, { ui: stub({ syncLiveDock: () => { calls.dock = (calls.dock || 0) + 1; } }) });
  await stream.receiveEvent({ id: 11, type: 'compaction.running', thread_id: 'other', payload: { compacting: true } });
  assert.equal(S.compacting, false, 'another chat\'s compaction');
  await stream.receiveEvent({ id: 12, type: 'compaction.running', thread_id: 't', payload: { compacting: true } });
  assert.equal(S.compacting, true);
  assert.equal(calls.dock, 1, 'the status line shows it');
  await stream.receiveEvent({ id: 13, type: 'compaction.running', thread_id: 't', payload: { compacting: false } });
  assert.equal(S.compacting, false);
  const apply = createApply(deps({ net: stub({ api: async () => ({ unchanged: true, compacting: true }), unpackThread: (data) => data, queuedParam: () => '' }) }));
  await apply.reconcileThread();
  assert.equal(S.compacting, true, 'a read of an unchanged chat still says one is running');
});

test('events resent by a gap replay fire only the open thread\'s run updates', async () => {
  baseState({ messages: [{ id: 'm', role: 'assistant', content: '' }], cursor: 40, viewCursor: 40, replayedThrough: 90,
    activeRun: { id: 'r', message_id: 'm', status: 'running' } });
  const calls = {};
  const applied = [];
  const stream = makeStream(calls, { applyProgressPayload: (msg, payload) => applied.push(payload) });
  await stream.receiveEvent({ id: 41, type: 'run.completed', thread_id: 'other', payload: { run_id: 'x', message: { content: 'done' } } });
  await stream.receiveEvent({ id: 42, type: 'thread.updated', thread_id: 'other', payload: { id: 'other', revision: 2 } });
  assert.equal(calls.notify, undefined, 'an already-handled completion does not notify twice');
  assert.equal(S.cursor, 42);
  await stream.receiveEvent({ id: 43, type: 'run.progress', thread_id: 't', payload: { run_id: 'r', message_id: 'm' } });
  assert.equal(applied.length, 1, 'the open thread\'s missed patch is applied');
  await stream.receiveEvent({ id: 91, type: 'run.completed', thread_id: 'other', payload: { run_id: 'x', message: { content: 'done' } } });
  assert.equal(calls.notify, 1, 'events past the replay are handled normally');
});

test('a finished turn alerts once: the in-app card while the page is in front, else the OS alert', () => {
  const got = [];
  let focused = true;
  global.document = { visibilityState: 'visible', hasFocus: () => focused };
  window.fusePush = { push: false, local: true, show: () => got.push('os') };
  const status = createStatus(deps({ notices: stub({ turnDone: () => got.push('card') }), sidebar: stub({ threadById: () => null }) }));
  const done = (payload = {}) => { got.length = 0; status.notifyTurnDone('other', payload, 'run.completed'); return got.join(); };
  try {
    baseState({ syncState: 'live' });
    assert.equal(done(), 'card', 'in front of the user: the card only');
    focused = false;
    assert.equal(done(), 'os', 'away: the OS alert only');
    assert.equal(done({ settled: false }), '', 'a turn still owed reports alerts later');
    S.syncState = 'connecting';
    assert.equal(done(), 'card', 'missed while the socket was down: no OS alert on wake');
    window.fusePush.local = false;
    window.fusePush.push = true;
    assert.equal(done(), '', 'away with Web Push: the server alerts');
    focused = true;
    assert.equal(done(), 'card', 'and sends none while a page is in front');
    window.fusePush.push = false;
    focused = false;
    S.syncState = 'live';
    assert.equal(done(), 'card', 'alerts off: the card waits for the user');
  } finally {
    delete global.document;
    delete window.fusePush;
  }
});

test('a thread event refreshes the search without clearing its hits', async () => {
  baseState({ historyQuery: 'needle', searchActiveQuery: 'needle', searchThreads: [{ id: 'hit', title: 'Matched' }], cursor: 5 });
  const calls = {};
  await makeStream(calls).receiveEvent({ id: 6, type: 'thread.updated', thread_id: 'other', payload: { id: 'other', revision: 1 } });
  assert.deepEqual(S.searchThreads, [{ id: 'hit', title: 'Matched' }]);
  assert.equal(S.searchActiveQuery, 'needle');
  assert.equal(calls.search, 1);
});

test('a patch past a consumed gap reopens the socket at the snapshot cursor, once per cursor', async () => {
  const sockets = [];
  global.WebSocket = class { constructor(url) { this.url = String(url); sockets.push(this); } close() {} send() {} };
  baseState({ messages: [{ id: 'm', role: 'assistant', content: 'Hel' }], cursor: 90, viewCursor: 40, syncInitialized: true, socket: null,
    activeRun: { id: 'r', message_id: 'm', status: 'running' }, HEARTBEAT_MS: 35000, reconnectAttempt: 0, syncEpoch: 0 });
  const calls = {};
  const gap = () => { throw Object.assign(new Error('Output checkpoint mismatch'), { gap: true }); };
  const stream = makeStream(calls, { applyProgressPayload: gap });
  const deliver = async (ws, events) => { ws.onmessage({ data: JSON.stringify({ type: 'events', events }) }); await tick(); await tick(); };
  const warn = console.warn;
  console.warn = noop;
  try {
    await stream.connectSync(false, true);
    assert.equal(sockets.length, 1);
    await deliver(sockets[0], [{ id: 91, type: 'run.progress', thread_id: 't', payload: { run_id: 'r', message_id: 'm' } },
      { id: 92, type: 'run.progress', thread_id: 't', payload: { run_id: 'r', message_id: 'm' } }]);
    assert.equal(sockets.length, 2, 'the gap reopens the socket');
    assert.equal(new URL(sockets[1].url).searchParams.get('cursor'), '40', 'replay starts at the snapshot cursor');
    assert.equal(S.replayedThrough, 90, 'events up to the old cursor are marked handled');
    assert.equal(calls.reconcile, undefined, 'no refetch while the replay can close the gap');
    await deliver(sockets[1], [{ id: 41, type: 'run.progress', thread_id: 't', payload: { run_id: 'r', message_id: 'm' } }]);
    assert.equal(sockets.length, 2, 'a replay that cannot close the gap is not repeated');
    assert.equal(calls.reconcile, 1, 'it falls back to a snapshot');
  } finally {
    console.warn = warn;
  }
});

test('a resync that replays from a live run\'s cursor does not refire handled events', async () => {
  global.WebSocket = class { constructor(url) { this.url = String(url); } close() {} send() {} };
  baseState({ cursor: 80, viewCursor: 80, socket: null, HEARTBEAT_MS: 35000, reconnectAttempt: 0, syncEpoch: 0, syncInitialized: true,
    activeRun: { id: 'r', message_id: 'm', status: 'running' } });
  const calls = {};
  const routes = { '/chat/sync': { cursor: 100, threads: [], projects: [] }, '/chat/threads?archived=1': { archived: [] } };
  // The live run's snapshot is durable only up to its stamp.
  const stream = makeStream(calls, { reconcileThread: async () => { S.viewCursor = 60; } },
    { net: stub({ api: async (path) => routes[path], isLive: () => true }) });
  await stream.connectSync(true);
  assert.equal(S.cursor, 60, 'the socket replays from the snapshot cursor');
  assert.equal(S.replayedThrough, 80);
  await stream.receiveEvent({ id: 70, type: 'run.completed', thread_id: 'other', payload: { run_id: 'x' } });
  assert.equal(calls.notify, undefined, 'a completion already handled does not notify again');
  await stream.receiveEvent({ id: 90, type: 'run.completed', thread_id: 'other', payload: { run_id: 'y' } });
  assert.equal(calls.notify, 1, 'one missed while disconnected still does');
});

test('a reconcile that only confirms the view joins the identical read in flight', async () => {
  baseState({ viewCursor: 7, threadWatermark: 7, loadEpoch: 0 });
  const replies = [];
  const apply = createApply(deps({
    net: stub({ api: () => new Promise((resolve) => replies.push(resolve)), unpackThread: (data) => data, queuedParam: () => '' }),
  }));
  const first = apply.reconcileThread(true);
  assert.equal(apply.reconcileThread(true), first, 'same thread, cursors and epoch: one request');
  assert.notEqual(apply.reconcileThread(), first, 'a caller acting on an event reads again');
  assert.equal(replies.length, 2);
  S.viewCursor = 8;
  apply.reconcileThread(true);
  assert.equal(replies.length, 3, 'a view that moved is not the same read');
  replies.forEach((reply) => reply({ unchanged: true }));
  await tick();
  apply.reconcileThread(true);
  assert.equal(replies.length, 4, 'a finished read is not reused');
});

test('the first sync opens the linked thread from the history and the socket beside the archive, and does not refire what the history holds', async () => {
  global.WebSocket = class { constructor(url) { this.url = String(url); } close() {} send() {} };
  baseState({ currentId: '', cursor: 0, viewCursor: 0, socket: null, HEARTBEAT_MS: 35000, reconnectAttempt: 0, syncEpoch: 0, syncInitialized: false,
    archivedThreads: [{ id: 'stale', revision: 1, updated_at: '1' }] });
  const calls = {};
  let archive;
  const routes = { '/chat/sync': async () => ({ cursor: 100, threads: [], projects: [] }),
    '/chat/threads?archived=1': () => new Promise((resolve) => { archive = resolve; }) };
  const drop = (id) => { S.archivedThreads = S.archivedThreads.filter((item) => item.id !== id); };
  const sidebar = stub({ threadById: () => null, resetSearchLists: noop, threadGone: drop,
    upsertLocal: (row) => { drop(row.id); S.archivedThreads.push(row); } });
  const stream = makeStream(calls, {}, { net: stub({ api: (path) => routes[path](), isLive: () => true }), sidebar });
  let opened = 0;
  // The thread's snapshot was taken before the sync answered.
  await stream.connectSync(true, false, () => { opened += 1; Object.assign(S, { currentId: 't', viewCursor: 90 }); });
  assert.equal(opened, 1, 'the history is in: the thread opens');
  assert.ok(archive, 'the archive is still loading');
  const socket = new URL(S.socket.url);
  assert.equal(socket.searchParams.get('cursor'), '90', 'the socket replays from the snapshot cursor');
  assert.equal(socket.searchParams.get('thread'), 't', 'and names the thread it shows');
  await stream.receiveEvent({ id: 95, type: 'run.completed', thread_id: 'other', payload: { run_id: 'x' } });
  assert.equal(calls.notify, undefined, 'the history already showed that run as finished');
  await stream.receiveEvent({ id: 101, type: 'run.completed', thread_id: 'other', payload: { run_id: 'y' } });
  assert.equal(calls.notify, 1);
  // Events the socket applied before the archive landed keep what they left.
  await stream.receiveEvent({ id: 102, type: 'thread.updated', thread_id: 'mine', payload: { id: 'mine', revision: 3, archived: true, updated_at: '4' } });
  await stream.receiveEvent({ id: 103, type: 'thread.deleted', thread_id: 'gone', payload: { id: 'gone' } });
  archive({ archived: [{ id: 'gone', revision: 1, updated_at: '2' }, { id: 'mine', revision: 2, updated_at: '2' }, { id: 'old', revision: 1, updated_at: '3' }] });
  await tick();
  assert.deepEqual(S.archivedThreads.map((item) => [item.id, item.revision]), [['mine', 3], ['old', 1]]);
});

test('a turn end the view applied claims its event; a label change and a recap need no thread read', async () => {
  baseState({ messages: [{ id: 'u', role: 'user', content: 'Hi' }, { id: 'm', role: 'assistant', content: 'Hel' }],
    activeRun: { id: 'r', message_id: 'm', status: 'running' }, cursor: 10, viewCursor: 10, threadWatermark: 10,
    threadRecaps: [], dismissedRecapAnchors: new Map() });
  const calls = {};
  const stream = makeStream(calls, { acceptLabels: (row) => { calls.labels = row.title; } }, {
    transcript: stub({ captureThreadViewport: () => ({}), visibleRecaps: (data) => data.recaps, paintRecaps: () => { calls.recaps = (calls.recaps || 0) + 1; } }),
  });
  await stream.receiveEvent({ id: 11, type: 'run.completed', thread_id: 't', payload: { run_id: 'r', message_id: 'm', message: { content: 'Hello' }, revision: 4 } });
  assert.equal(S.messages[1].content, 'Hello');
  assert.deepEqual([S.viewCursor, S.threadWatermark, S.serverRevision, calls.reconcile, calls.recaps], [11, 11, 4, 1, 1], 'its reconcile is answered unchanged');
  await stream.receiveEvent({ id: 12, type: 'thread.updated', thread_id: 't', payload: { id: 't', revision: 5, title: 'Renamed', labels_only: true } });
  assert.deepEqual([S.serverRevision, calls.labels, calls.reconcile], [5, 'Renamed', 1]);
  await stream.receiveEvent({ id: 13, type: 'recap.updated', thread_id: 't', payload: { anchor_id: 'm', text: 'What happened', next: ['Fix the test'] } });
  assert.deepEqual(S.threadRecaps, [{ anchor_id: 'm', text: 'What happened', next: ['Fix the test'] }]);
  assert.deepEqual([calls.recaps, calls.reconcile], [2, 1]);
});

test('a compacted patch of the open thread reopens the socket there once, then reads the thread', async () => {
  const sockets = [];
  global.WebSocket = class { constructor(url) { this.url = String(url); sockets.push(this); } close() {} send() {} };
  baseState({ messages: [{ id: 'm', role: 'assistant', content: 'Hel' }], cursor: 90, viewCursor: 80, syncInitialized: true, socket: null,
    activeRun: { id: 'r', message_id: 'm', status: 'running' }, HEARTBEAT_MS: 35000, reconnectAttempt: 0, syncEpoch: 0 });
  const calls = {};
  const stream = makeStream(calls);
  const tick91 = { id: 91, type: 'run.tick', thread_id: 't', payload: { run_id: 'r' } };
  await stream.receiveEvent(tick91);
  assert.equal(sockets.length, 1, 'the socket reopens');
  const url = new URL(sockets[0].url);
  assert.deepEqual([url.searchParams.get('cursor'), url.searchParams.get('thread'), S.cursor], ['90', 't', 90], 'at this event, for this thread');
  await stream.receiveEvent(tick91);
  assert.deepEqual([sockets.length, calls.reconcile, S.cursor], [1, 1, 91], 'compacted again: the snapshot instead');
  await stream.receiveEvent({ id: 92, type: 'run.tick', thread_id: 'other', payload: { run_id: 'x' } });
  assert.deepEqual([sockets.length, calls.reconcile, S.cursor], [1, 1, 92], 'another thread\'s tick is only counted');
});

test('a thread event that cannot change a hit row leaves the search to its slow refresh', async () => {
  baseState({ historyQuery: 'needle', cursor: 5 });
  const later = [];
  const row = { id: 'other', title: 'Old', revision: 1, running: false, unread: false, pinned: false, archived: false };
  const stream = makeStream({}, {}, { sidebar: stub({ queueSearch: (slow) => later.push(Boolean(slow)), threadById: () => row }) });
  await stream.receiveEvent({ id: 6, type: 'thread.updated', thread_id: 'other', payload: { id: 'other', revision: 2, title: 'Old', running: false } });
  await stream.receiveEvent({ id: 7, type: 'thread.updated', thread_id: 'other', payload: { id: 'other', revision: 3, title: 'New' } });
  await stream.receiveEvent({ id: 8, type: 'thread.updated', thread_id: 'other', payload: { id: 'other', revision: 4, title: 'Old', running: true } });
  await stream.receiveEvent({ id: 9, type: 'thread.deleted', thread_id: 'other', payload: { id: 'other' } });
  assert.deepEqual(later, [true, false, false, false]);
});

function makeQueue(completeTurn) {
  return createQueue(deps({ net: stub({ api: async () => ({}) }), sync: stub(), send: stub({ completeTurn }) }));
}

test('a queued item stays in flight when another tab reloads the queue; a refused send stays queued', async () => {
  localStorage.clear();
  baseState({ currentId: 'q' });
  let finish;
  const queue = makeQueue(() => new Promise((resolve) => { finish = resolve; }));
  assert.equal(queue.enqueueTurn('first', []), true);
  const draining = queue.drainQueue();
  assert.equal(queue.queueItemSending(S.queuedTurns[0]), true);
  queue.loadQueue();
  assert.equal(queue.queueItemSending(S.queuedTurns[0]), true, 'the fresh copy from storage is still sending');
  queue.holdQueueForStop('other-run');
  assert.equal(queue.queueHeld(), false, 'a Stop hold skips the message being sent');
  finish(false);
  await draining;
  assert.equal(queue.queueItemSending(S.queuedTurns[0]), false);
  assert.equal(S.queuedTurns.length, 1);
});

test('Resume releases what a Stop held, never what a call saved for later', async () => {
  localStorage.clear();
  baseState({ currentId: 'q', queuedTurns: [{ id: 'typed', text: 'typed' }, { id: 'voice-call-saved-1', text: 'later' }] });
  const released = [];
  const queue = createQueue(deps({ net: stub({ api: async (_url, opts) => { if (opts?.body) released.push(JSON.parse(opts.body).id); return {}; } }),
    sync: stub(), send: stub({ completeTurn: async () => true }) }));
  queue.holdQueued('typed');
  queue.holdQueued('voice-call-saved-1');
  await queue.resumeQueue();
  assert.ok(released.includes('typed') && !released.includes('voice-call-saved-1'));
  assert.equal(queue.queueHeld(), true, 'the saved one is still held');
});

test('a queued send that fails after its chat was replaced stays with its own chat', async () => {
  localStorage.clear();
  baseState({ currentId: 'a' });
  let finish;
  const queue = makeQueue(() => new Promise((resolve) => { finish = resolve; }));
  assert.equal(queue.enqueueTurn('for a', []), true);
  const draining = queue.drainQueue();
  S.currentId = 'b';
  finish(false);
  await draining;
  assert.deepEqual(readQueue('b'), []);
  assert.equal(readQueue('a').length, 1);
});

test('a Cancel the server has not confirmed holds the queue until a retry lands', async () => {
  localStorage.clear();
  baseState({ currentId: 'c' });
  let failing = true;
  const deletes = [];
  const sent = [];
  const api = async (url, opts) => {
    if (opts?.method !== 'DELETE') return {};
    deletes.push(url);
    if (failing) throw Object.assign(new Error('Request failed (503)'), { status: 503 });
  };
  const queue = createQueue(deps({ net: stub({ api }), sync: stub(), send: stub({ completeTurn: async (text) => { sent.push(text); return true; } }) }));
  assert.equal(queue.enqueueTurn('cancel me', []), true);
  assert.equal(queue.enqueueTurn('keep me', []), true);
  queue.removeQueuedTurn(0);
  await tick();
  await queue.drainQueue();
  assert.deepEqual(sent, [], 'a 503 is no confirmation: nothing sends');
  assert.equal(deletes.length, 2, 'the drain retried the Cancel first');
  failing = false;
  await queue.drainQueue();
  assert.deepEqual(sent, ['keep me']);
  assert.equal(deletes.length, 3);
});

test('a reload retries offline Cancels before any mirrors, even without opening the chat', async () => {
  localStorage.clear();
  baseState({ currentId: 'offline' });
  const offline = createQueue(deps({ net: stub({ api: async () => { throw new Error('offline'); } }), sync: stub() }));
  offline.enqueueTurn('cancel me', []);
  offline.enqueueTurn('keep me', []);
  const id = S.queuedTurns[0].id;
  offline.removeQueuedTurn(0);
  await tick();
  assert.deepEqual(readQueue('offline').map((item) => item.text), ['keep me']);
  assert.deepEqual(pendingQueueDeletes(), [['offline', id]]);

  baseState({ currentId: null });
  const calls = [];
  let confirm;
  const api = async (path, opts) => {
    calls.push([opts.method, path]);
    if (opts.method === 'DELETE') await new Promise((resolve) => { confirm = resolve; });
    return {};
  };
  const reloaded = createQueue(deps({ net: stub({ api }), sync: stub() }));
  await tick();
  assert.deepEqual(calls, [['DELETE', '/chat/threads/offline/queue/' + id]]);
  S.currentId = 'offline';
  reloaded.loadQueue();
  await tick();
  assert.equal(calls.length, 1, 'no mirror while cancellation is unconfirmed');
  confirm();
  await tick();
  assert.deepEqual(calls[1], ['POST', '/chat/threads/offline/queue']);
  assert.deepEqual(pendingQueueDeletes(), []);
  assert.deepEqual(readQueue('offline').map((item) => item.text), ['keep me']);
});

test('a copy older than server receipts waits for explicit Send now, including an old immediate item', async () => {
  localStorage.clear();
  baseState({ currentId: 'stale' });
  writeQueueItem('stale', { id: 'old', text: 'old copy', created: Date.now() - 31 * 86400000, immediate: true });
  const sent = [];
  const queue = createQueue(deps({ net: stub({ api: async (_url, opts) => { if (opts) sent.push('mirror'); return {}; } }), sync: stub(),
    send: stub({ completeTurn: async (text) => { sent.push(text); return true; } }) }));
  queue.loadQueue();
  await queue.drainQueue();
  await tick();
  assert.deepEqual(sent, []);
  assert.equal(queue.queueHeld(), true);
  await queue.sendQueuedNow(S.queuedTurns[0]);
  await tick();
  assert.deepEqual(sent, ['old copy']);
  assert.deepEqual(readQueue('stale'), []);
});

test('opening a chat restores context and tools before mirroring its queue', async () => {
  localStorage.clear();
  const target = { id: 'b', revision: 1, event_cursor: 0, run: { status: 'running' }, context: 'for b',
    tools: ['code_none'], model: 'new', reasoning_effort: 'high' };
  baseState({ currentId: 'a', threadContext: 'for a', codeMode: 'mixed', searchOn: true, modelsById: new Map([['new', {}]]),
    threads: [target], archivedThreads: [], drafts: new Map(), draftFiles: new Map(), permCards: new Map(), input: { value: '' },
    root: { classList: { contains: () => false, add: noop, remove: noop }, querySelector: () => null }, socket: null, searchOpen: false });
  writeQueueItem('b', { id: 'queued', text: 'next', created: Date.now() });
  const posted = [];
  const net = stub({ fetchThreadSnapshot: async () => target, api: async (path, opts) => { posted.push(JSON.parse(opts.body)); return {}; } });
  const panels = stub({ codeModeOf: (tools) => tools[0].slice(5), enabledTools: () => [...(S.searchOn ? ['web_search'] : []), 'code_' + S.codeMode] });
  const picker = stub({ currentEffort: () => S.threadEffort?.value });
  const turns = createQueue(deps({ net, panels, picker, sync: stub() }));
  const threads = createThreads(deps({ net, panels, picker, turns, sync: stub(), undo: stub(), render: stub(), drawer: stub(), spinners: stub() }));
  const previous = window.matchMedia;
  window.matchMedia = () => ({ matches: false });
  try { await threads.openThread('b'); await turns.mirrorsSettled(); }
  finally { window.matchMedia = previous; }
  assert.equal(posted.length, 1);
  assert.deepEqual([posted[0].model, posted[0].context, posted[0].tools, posted[0].reasoning_effort], ['new', 'for b', ['code_none'], 'high']);
});

test('a cold chat is usable before its meter arrives and a late meter cannot change another chat', async () => {
  const rows = ['a', 'b'].map(id => ({ id, model: 'm', revision: 2, event_cursor: 9, run: null,
    meter_pending: true, messages: [{ id: 'u', role: 'user', content: id }] }));
  baseState({ threads: rows, archivedThreads: [], modelsById: new Map([['m', {}]]), drafts: new Map(), draftFiles: new Map(),
    permCards: new Map(), input: { value: '' }, socket: null, searchOpen: false,
    root: { classList: { contains: () => false, add: noop, remove: noop }, querySelector: () => null } });
  const pending = [], accepted = [];
  const net = stub({ fetchThreadSnapshot: async id => rows.find(row => row.id === id),
    api: () => new Promise(resolve => pending.push(resolve)) });
  const threads = createThreads(deps({ net, sync: stub(), undo: stub(), render: stub(), drawer: stub(), spinners: stub(),
    transcript: stub({ whenIdle: fn => fn() }), context: stub({ acceptMeter: m => accepted.push(m.used) }) }));
  const previous = window.matchMedia;
  window.matchMedia = () => ({ matches: false });
  try {
    await threads.openThread('a');
    assert.equal(S.loading, false);
    assert.equal(S.messages[0].content, 'a');
    await threads.openThread('b');
    pending[0]({ id: 'a', revision: 2, run_id: null, meter: { used: 42 }, context_cut: { id: 'u' } });
    pending[1]({ id: 'b', revision: 2, run_id: null, meter: { used: 17 } });
    await tick();
    assert.deepEqual(accepted, [17]);
    assert.equal(S.contextCut, null);
  } finally { window.matchMedia = previous; }
});

test('a reconnect rechecks an unchanged thread and ignores a late cold-catalog reading', async () => {
  global.WebSocket = class { close() {} send() {} };
  baseState({ cursor: 9, viewCursor: 9, syncInitialized: true, socket: null, HEARTBEAT_MS: 35000,
    reconnectAttempt: 1, syncEpoch: 0, modelId: '', requestedModel: 'm' });
  const pending = [], accepted = [];
  const threads = createThreads(deps({ transcript: stub({ whenIdle: fn => fn() }),
    net: stub({ api: url => new Promise(resolve => pending.push({ url, resolve })) }),
    context: stub({ acceptMeter: m => accepted.push(m.limit) }) }));
  const stream = makeStream({}, {}, { sidebar: threads, persist: stub({ flushPending: async () => {} }) });
  const reply = limit => ({ id: 't', revision: 3, run_id: null, meter: { model: 'm', used: 544000, limit } });
  try {
    threads.refreshMeter();
    await stream.connectSync(false, true);
    S.socket.onmessage({ data: JSON.stringify({ type: 'ready', cursor: 9 }) });
    await tick();
    assert.equal(pending.length, 2);
    assert.match(pending[1].url, /meter=only/);
    S.modelId = 'm'; // The requested id is now listed.
    pending[1].resolve(reply(1000000));
    pending[0].resolve(reply(200000));
    await tick();
    assert.deepEqual(accepted, [1000000]);
  } finally { delete S.requestedModel; }
});

function makeSend(api, extra = {}) {
  // The pending bubble is built from theme markup through a <template>.
  global.document = { createElement: () => ({ className: '', setAttribute: noop, append: noop, remove: noop, textContent: '', content: { firstElementChild: { remove: noop } } }) };
  global.requestAnimationFrame = (fn) => fn();
  S.log.after = noop;
  const persist = createPersist({});
  return createSend(deps({
    net: stub({ requireLive: () => true, api, unpackThread: (data) => data }),
    sync: stub({ flushPending: async () => {}, setPendingTurn: persist.setPendingTurn }),
    sidebar: stub({ snapshotMessages: () => [] }),
    overlays: stub(), panels: stub({ enabledTools: () => [] }), picker: stub({ currentEffort: () => 'low' }), queue: stub(),
    ...extra,
  }));
}

test('Send appends to a streamed tail; the prefix preserves live progress and completes the undo point', async () => {
  const msg = (id, role) => ({ id, role, content: id });
  const rows = [msg('u1', 'user'), msg('a1', 'assistant'), msg('u2', 'user'), msg('a2', 'assistant')];
  const full = { id: 'long', revision: 3, event_cursor: 10, thread_cursor: 9, messages: rows, running: false, model: 'm' };
  baseState({ threads: [full], archivedThreads: [], modelsById: new Map([['m', {}]]), drafts: new Map(), draftFiles: new Map(),
    permCards: new Map(), input: { value: '' }, socket: null, searchOpen: false, loadEpoch: 0,
    root: { classList: { contains: () => false, add: noop, remove: noop }, querySelector: () => null } });
  let finish, posted;
  const net = stub({ requireLive: () => true, fetchThreadSnapshot: (id, show) => new Promise(resolve => {
    finish = () => resolve(full);
    show({ ...full, partial: true, message_count: rows.length, messages: rows.slice(2) });
  }) });
  const transcript = stub({ setPartialTranscript: value => { S.partialTranscript = value; }, captureThreadViewport: () => ({}) });
  const undo = createUndo(deps({ net, traces: { ...createMerge({}), runIsActive } }));
  const sync = stub({ ...createApply(deps({ transcript, sidebar: stub(undo) })), setPendingTurn: createPersist({}).setPendingTurn });
  const threads = createThreads(deps({ net, sync, transcript, undo, render: stub(), drawer: stub(), spinners: stub() }));
  const send = makeSend(async (url, opts) => {
    posted = JSON.parse(opts.body);
    return { thread: { ...full, revision: 4, event_cursor: 12, thread_cursor: 12, messages_from: 4, after_id: 'a2', base_revision: 3,
      messages: [msg('u3', 'user'), msg('a3', 'assistant')], run: { id: 'r', message_id: 'a3', status: 'running' } } };
  }, { sync, sidebar: undo });
  const previous = window.matchMedia;
  window.matchMedia = () => ({ matches: false });
  try {
    const opening = threads.openThread('long');
    await tick();
    assert.equal(S.loading, false);
    assert.throws(() => undo.snapshotMessages(), /still loading/);
    assert.equal(undo.mutateTranscript(() => assert.fail('edited a tail')), false);
    assert.equal(await send.completeTurn('replace', [], { truncatedTo: 0 }), false);
    assert.equal(await send.completeTurn('append', null), true);
    assert.equal(posted.expected_revision, 3);
    assert.ok(posted.command_id && !('messages' in posted) && !('replace_from' in posted));
    assert.equal(S.partialTranscript, true);
    assert.deepEqual(S.messages.map(m => m.id), ['u2', 'a2', 'u3', 'a3']);
    assert.deepEqual(S.undoStack, []);
    S.viewCursor = 14;
    S.messages.at(-1).content = 'streamed';
    finish();
    await opening;
    assert.equal(S.partialTranscript, false);
    assert.deepEqual([S.serverRevision, S.viewCursor, S.activeRun.id, S.messages.at(-1).content], [4, 14, 'r', 'streamed']);
    assert.deepEqual(S.messages.map(m => m.id), ['u1', 'a1', 'u2', 'a2', 'u3', 'a3']);
    assert.deepEqual(S.undoStack.at(-1).map(m => m.id), ['u1', 'a1', 'u2', 'a2']);
  } finally { window.matchMedia = previous; }
});

test('a mismatched append receipt requests the whole thread, never promoting the tail', async () => {
  baseState({ partialTranscript: true, historyTail: { offset: 10, revision: 3, waiting: true, appends: [] }, loadEpoch: 0,
    messages: [{ id: 'a', role: 'assistant' }], input: { value: '' }, pendingAttachments: [], drafts: new Map(), draftFiles: new Map() });
  const reads = [];
  const apply = createApply(deps({ net: stub({ queuedParam: () => '', unpackThread: d => d,
    api: async url => { reads.push(url); return { unchanged: true }; } }) }));
  const send = makeSend(async () => ({ thread: { id: 't', revision: 4, event_cursor: 6, base_revision: 3,
    messages_from: 11, after_id: 'different', messages: [] } }), {
    sync: stub({ ...apply, setPendingTurn: createPersist({}).setPendingTurn }),
  });
  await send.completeTurn('append', null);
  assert.deepEqual(reads, ['/chat/threads/t?pack=1']);
  assert.equal(S.partialTranscript, true);
});

test('an accepted send is no longer unconfirmed when the chat changed mid-request', async () => {
  baseState({ currentId: 't1', input: { value: '' }, pendingAttachments: [], drafts: new Map(), draftFiles: new Map(), threadContext: '' });
  let inFlight;
  const send = makeSend(async () => {
    inFlight = S.pendingTurns.has('t1');
    S.generation += 1; S.currentId = null;
    return { thread: { id: 't1' } };
  });
  await send.completeTurn('hello', []);
  assert.equal(inFlight, true, 'unconfirmed while the request is in flight');
  assert.equal(S.pendingTurns.has('t1'), false);
  assert.equal(sessionStorage.getItem(S.STORE_PENDING_TURN || 'fuse.chat.pendingTurn'), null);
});

test('a failed retry puts its text and files back in the empty composer', async () => {
  const files = [{ id: 'f1', name: 'notes.txt', kind: 'text', data: 'x' }];
  baseState({ messages: [{ id: 'u', role: 'user', content: 'old', attachments: files }, { id: 'a', role: 'assistant', content: 'reply' }],
    input: { value: '' }, pendingAttachments: [], drafts: new Map(), draftFiles: new Map(), threadContext: '' });
  const send = makeSend(async () => { throw Object.assign(new Error('Server error'), { status: 503 }); });
  assert.equal(await send.completeTurn('old', files.slice(), { undoSnap: [], truncatedTo: 0 }), false);
  assert.equal(S.input.value, 'old');
  assert.deepEqual(S.pendingAttachments, files);
});

test('a chat left while it works keeps its spinner, and a resumed one gets it back', async () => {
  const row = (id, running) => ({ id, running, kind: 'project', host_id: 1, project_id: id === 'c' ? 8 : 7 });
  baseState({ currentId: 'a', activeRun: { id: 'r', message_id: 'm', status: 'running' }, agentsLoadedFor: 'a', jobsRows: [],
    threads: [row('a', true), row('b', false), row('c', false)], archivedThreads: [], serverRunning: new Map([['a', true], ['b', false]]) });
  global.document = { addEventListener: noop, body: { classList: { toggle: noop } } };
  const byId = (id) => S.threads.find((item) => item.id === id);
  const spinners = createSpinners(deps({ threads: { threadById: byId } }));
  const status = createStatus(deps({ sidebar: stub({ threadById: byId, currentThreadBusy: spinners.currentThreadBusy }), picker: stub({ heldHints: () => [] }) }));
  // New chat clears the view's run before it leaves the chat (chat.js clearChatState).
  S.activeRun = null;
  status.setRunning();
  assert.equal(byId('a').running, false);
  S.currentId = null;
  spinners.releaseRow('a');
  assert.equal(byId('a').running, true);

  const stream = makeStream({}, {}, { sidebar: stub({ threadById: byId }) });
  await stream.receiveEvent({ id: 5, type: 'run.resumed', thread_id: 'b', payload: { run_id: 'r2', message_id: 'm2' } });
  assert.equal(byId('b').running, true);
  assert.equal(S.serverRunning.get('b'), true);

  // A project's own row works while any of its sessions does.
  const projects = createProjects(deps({ spinners, threads: stub({ sessionProject: () => null }), render: stub({ historyIcons: () => ({}) }) }));
  const working = (id) => projects.projectBlock({ id, host_id: 1, running: false }).row.running;
  assert.deepEqual([working(7), working(8)], [true, false]);
});

test('a reply built before a turn started or ended never overrides what the socket said', async () => {
  baseState({ currentId: 'other', threads: [], archivedThreads: [], drafts: new Map() });
  Object.assign(S, { titleEl: null, projectChip: null, welcomeEl: null, archiveLoaded: true, root: { classList: { toggle: noop }, querySelector: () => null } });
  global.document = { title: '', addEventListener: noop };
  const threads = createThreads(deps({ spinners: { currentThreadBusy: () => false }, projects: stub(), render: stub(), hostStats: stub() }));
  const stream = makeStream({}, {}, { sidebar: stub({ threadById: threads.threadById, upsertLocal: threads.upsertLocal }) });
  const row = (revision, running, more) => ({ id: 'a', title: 'A', revision, running, updated_at: '1', ...more });
  const event = (id, payload) => stream.receiveEvent({ id, type: 'thread.updated', thread_id: 'a', payload });
  const shown = () => threads.threadById('a').running;

  threads.upsertLocal(row(1, false));
  assert.equal(shown(), false, 'a chat the socket has not named takes the reply');
  await event(1, row(2, true));
  threads.upsertLocal(row(3, false, { title: 'Renamed', run: null }));
  assert.equal(shown(), true, 'a rename built before the turn started');
  assert.equal(threads.threadById('a').title, 'Renamed');
  threads.upsertLocal(row(4, false, { pinned: true }));
  threads.upsertLocal(row(5, false, { archived: true }));
  assert.equal(shown(), true, 'a pin and an archive');
  await event(2, row(5, false, { archived: true }));
  threads.upsertLocal(row(6, true, { run: { status: 'running' } }));
  assert.equal(shown(), false, 'a reply built before the turn ended');
});

test('a history repaint keeps the longest run of rows already in order and moves only the rest', () => {
  const kept = (seq) => [...longestRun(seq)].sort((a, b) => a - b);
  assert.deepEqual(kept([0, 1, 2, 3]), [0, 1, 2, 3]);
  // One row climbs to the top: only it moves.
  assert.deepEqual(kept([2, 0, 1, 3]), [1, 2, 3]);
  // One row sinks: the rows it passed stay put.
  assert.deepEqual(kept([1, 2, 3, 0]), [0, 1, 2]);
  // New rows (-1) are always inserted.
  assert.deepEqual(kept([-1, 0, -1, 1]), [1, 3]);
  assert.deepEqual(kept([]), []);
});

test('the what\'s-new notice splits each change into its area and the change', () => {
  const body = "• Connector 1.10.0: exec takes env\n• Fix a toast: and more\n• What's new: a: b\n• No area here\n…and 3 more";
  assert.deepEqual(changeRows(body), [
    { label: 'Connector 1.10.0', text: 'exec takes env' },
    { label: 'Fix a toast', text: 'and more' },
    { label: "What's new", text: 'a: b' },
    { text: 'No area here' },
    { text: '…and 3 more' },
  ]);
  assert.deepEqual(changeRows(''), []);
});

test('a corrupt or id-less queue record is dropped; the rest of the queue still reads', () => {
  localStorage.clear();
  const key = 'fuse.chat.queue.c.item.';
  localStorage.setItem(key + 'a', JSON.stringify({ id: 'a', text: 'first', created: 1 }));
  localStorage.setItem(key + 'bad', '{not json');
  localStorage.setItem(key + 'n', JSON.stringify({ id: 7, text: 'numeric id', created: 2 }));
  localStorage.setItem(key + 'b', JSON.stringify({ id: 'b', text: 'second', created: 3 }));
  assert.deepEqual(readQueue('c').map((item) => item.id), ['a', 'b']);
  localStorage.setItem('fuse.chat.queue.d', '[{');
  assert.deepEqual(readQueue('d'), [], 'a corrupt legacy list reads as empty');
});

const ndjson = (lines) => ({ ok: true, status: 200, headers: { get: () => 'application/x-ndjson' },
  body: new Blob([lines.map((line) => JSON.stringify(line)).join('\n') + '\n']).stream() });
const jsonReply = (data) => ({ ok: true, status: 200, headers: { get: () => 'application/json' }, json: async () => data });

test('a split snapshot paints its tail, joins the rest, and opens again from the kept copy while unchanged', async () => {
  baseState({ cursor: 60 });
  localStorage.clear();
  global.document = { querySelector: () => null };
  const msg = (id) => ({ id, role: 'assistant', content: 'text ' + id });
  const head = { id: 't', revision: 4, event_cursor: 50, thread_cursor: 48, running: false, run: null, partial: true, message_count: 3, messages: [msg('m2')] };
  const rest = { id: 't', revision: 4, event_cursor: 50, thread_cursor: 48, rest: true, messages: [msg('m0'), msg('m1')] };
  const asked = [];
  let replies = [];
  global.fetch = async (url) => { asked.push(String(url)); return replies.shift(); };
  try {
    const net = createNet({ picker: stub(), sync: stub(), turns: stub() });
    const partials = [];
    replies = [ndjson([{ ...head, compaction: { meter: null } }, { ...rest, meter: { used: 1000 } }])];
    const full = await net.fetchThreadSnapshot('t', (data) => partials.push(data));
    assert.deepEqual(partials.map((data) => data.messages.map((m) => m.id)), [['m2']], 'the tail paints first');
    assert.deepEqual(full.messages.map((m) => m.id), ['m0', 'm1', 'm2']);
    assert.equal(full.compaction.meter.used, 1000);
    assert.equal(full.partial, undefined);
    assert.equal(full.message_count, undefined);
    assert.notEqual(full.messages[2], partials[0].messages[0], 'the joined tail is not the object the view was given');
    assert.match(asked[0], /stream=split/);
    assert.doesNotMatch(asked[0], /observed_thread_cursor/);
    full.messages[2].content = 'changed by the view';

    S.cursor = 70;
    replies = [jsonReply({ unchanged: true, event_cursor: 48, thread_cursor: 48 })];
    let preview;
    const validating = net.fetchThreadSnapshot('t', (data) => partials.push(data), undefined, (value) => { preview = value; });
    assert.deepEqual(preview, { revision: 4, text: 'text m2' });
    const again = await validating;
    assert.equal(again.compaction.meter.used, 1000);
    assert.match(asked[1], /observed_thread_cursor=48/);
    assert.deepEqual(again.messages.map((m) => [m.id, m.content]), [['m0', 'text m0'], ['m1', 'text m1'], ['m2', 'text m2']]);
    assert.equal(again.event_cursor, 70, 'current up to what the socket had consumed when asked');
    assert.equal(partials.length, 1);

    // Queued sends need a fresh read that names them.
    localStorage.setItem('fuse.chat.queue.t.item.q1', JSON.stringify({ id: 'q1', text: 'later', created: 1 }));
    replies = [ndjson([{ ...head, partial: undefined, message_count: undefined, messages: [msg('m0')] }])];
    await net.fetchThreadSnapshot('t', noop);
    assert.match(asked[2], /queued=q1/);
    assert.doesNotMatch(asked[2], /observed_thread_cursor/);
    localStorage.clear();

    // A thread whose run is live is not kept.
    replies = [ndjson([head, rest]), ndjson([{ ...head, running: true }, rest])];
    await net.fetchThreadSnapshot('t', noop);
    await net.fetchThreadSnapshot('t', noop);
    assert.match(asked[4], /observed_thread_cursor=48/);
    // Lines from two builds fall back to the ordinary whole read.
    replies = [ndjson([head, { ...rest, revision: 5 }]), jsonReply({ ...head, partial: undefined, messages: [msg('m0'), msg('m1'), msg('m2')] })];
    const healed = await net.fetchThreadSnapshot('t', noop);
    assert.doesNotMatch(asked[5], /observed_thread_cursor/, 'the live snapshot was not kept');
    assert.match(asked[6], /\?pack=1$/);
    assert.deepEqual(healed.messages.map((m) => m.id), ['m0', 'm1', 'm2']);

    const pages = rest.messages.map((msg, offset) => ({ ...rest, messages: [msg], offset }));
    replies = [ndjson([head, ...pages]), jsonReply({ unchanged: true })];
    for (let i = 0; i < 2; i++) {
      const paged = await net.fetchThreadSnapshot('t', noop);
      assert.deepEqual(paged.messages.map(m => m.id), ['m0', 'm1', 'm2']);
    }
    replies = [ndjson([head, ...pages.reverse()]), jsonReply(healed)];
    await net.fetchThreadSnapshot('t', noop);
    assert.match(asked.at(-1), /\?pack=1$/, 'out-of-order pages require a fresh copy');
  } finally {
    delete global.fetch;
    delete global.document;
  }
});

test('the snapshot cache keeps the most recently opened threads within its count, size and age', () => {
  let now = 0;
  const cache = createSnapshotCache({ entries: 2, chars: 10, ttl: 100, now: () => now });
  cache.put('a', ['aaaa'], 1);
  cache.put('b', ['bbbb'], 2);
  assert.equal(cache.get('a').cursor, 1, 'a is now the most recent');
  cache.put('c', ['cc'], 3);
  assert.deepEqual([cache.get('b'), cache.count, cache.chars], [null, 2, 6], 'the least recent went');
  cache.put('d', ['dddddd'], 4);
  assert.deepEqual([cache.get('a'), cache.get('c')?.cursor, cache.get('d')?.cursor, cache.chars], [null, 3, 4, 8], 'past the size, too');
  cache.put('e', ['x'.repeat(11)], 5);
  assert.equal(cache.get('e'), null, 'one bigger than the whole cache is not kept');
  now = 101;
  assert.equal(cache.get('c'), null, 'an old copy is dropped');
  cache.clear();
  assert.deepEqual([cache.count, cache.chars], [0, 0]);
});

test('a thread opened mid-reply gets its ticked patches back in the view answer, without reopening the socket', async () => {
  const sockets = [];
  global.WebSocket = class { constructor(url) { this.url = String(url); this.readyState = 1; this.sent = []; sockets.push(this); } close() {} send(text) { this.sent.push(JSON.parse(text)); } };
  global.WebSocket.OPEN = 1;
  baseState({ messages: [{ id: 'm', role: 'assistant', content: 'Hel' }], cursor: 90, viewCursor: 90, syncInitialized: true, socket: null,
    activeRun: { id: 'r', message_id: 'm', status: 'running' }, HEARTBEAT_MS: 35000, reconnectAttempt: 0, syncEpoch: 0 });
  const calls = {};
  const applied = [];
  const stream = makeStream(calls, { applyProgressPayload: (_msg, payload) => applied.push(payload.n) }, { persist: stub({ flushSave: async () => {}, flushPending: async () => {} }) });
  const deliver = async (ws, data) => { ws.onmessage({ data: JSON.stringify(data) }); await tick(); await tick(); };
  const open = (id, cursor) => {
    Object.assign(S, { currentId: id, viewCursor: cursor, messages: [{ id: 'm2', role: 'assistant', content: 'Wor' }], activeRun: { id: 'r2', message_id: 'm2', status: 'running' } });
    sendThreadView();
  };
  await stream.connectSync(false, true);
  const ws = sockets[0];
  await deliver(ws, { type: 'ready', cursor: 90, view_replay: true });
  open('u', 85);
  assert.deepEqual(ws.sent.at(-1), { type: 'view', run_id: null, thread_id: 'u', cursor: 85 });
  const progress = (id, n) => ({ id, type: 'run.progress', thread_id: 'u', payload: { run_id: 'r2', message_id: 'm2', n } });
  const reconciles = calls.reconcile;
  await deliver(ws, { type: 'events', events: [{ id: 91, type: 'run.tick', thread_id: 'u', payload: { run_id: 'r2' } }] });
  assert.deepEqual([sockets.length, calls.reconcile, S.cursor], [1, reconciles, 91], 'a tick sent before the view is let go');
  await deliver(ws, { type: 'view', thread_id: 'u', events: [progress(84, 0), progress(88, 1), progress(91, 2)] });
  assert.deepEqual(applied, [1, 2], 'patches after the snapshot, in order');
  assert.deepEqual([S.viewCursor, S.cursor, sockets.length], [91, 91, 1]);
  await deliver(ws, { type: 'events', events: [progress(92, 3)] });
  assert.deepEqual([applied.at(-1), S.cursor], [3, 92]);

  // A server that cannot resend them: the waived tick reopens the socket, as before.
  open('w', 92);
  await deliver(ws, { type: 'events', events: [{ id: 93, type: 'run.tick', thread_id: 'w', payload: { run_id: 'r2' } }] });
  await deliver(ws, { type: 'view', thread_id: 'w', events: null });
  assert.equal(sockets.length, 2);
  assert.equal(new URL(sockets[1].url).searchParams.get('thread'), 'w');
});

test('agent and command reads share one request, and timer polls wait while agent events arrive', async () => {
  const realNow = Date.now;
  let now = 1_000_000;
  Date.now = () => now;
  let live = true;
  const asked = [];
  const net = stub({ isLive: () => live, api: async (path) => { asked.push(path); return { agents: [], jobs: [{ id: 'j', output: 'a', output_chars: 1, output_chars_exact: true }], recent: [] }; } });
  Object.assign(S, { currentId: 't', generation: 1, agentsRequest: null, agentsRefreshAgain: false, agentsRows: [], jobsRows: [], completedJobs: new Map(),
    agentLifecycle: new Map(), agentLifecycleEpoch: 0, agentsFailCount: 0, agentEventAt: 0, jobsListEl: null });
  const jobs = createJobs({ live: stub(), net, sync: stub(), traces: stub(), transcript: stub(), ui: stub() });
  const view = createView({ jobs, live: stub(), net, overlays: stub(), picker: stub(), sync: stub(), traces: stub(), transcript: stub(), ui: stub() });
  try {
    await view.refreshAgents();
    assert.deepEqual(asked, ['/chat/threads/t/work?'], 'one read for both');
    assert.deepEqual(S.jobsRows.map((job) => job.id), ['j']);
    S.agentEventAt = now;
    await view.refreshAgents({ poll: true });
    await jobs.refreshJobs();
    assert.equal(asked.length, 1, 'the socket is delivering agent events and the commands were just read');
    now += 7000;
    S.agentEventAt = now;
    await view.refreshAgents({ poll: true });
    assert.equal(asked.length, 2, 'rows that went stale are read even so');
    live = false;
    await view.refreshAgents({ poll: true });
    assert.equal(asked.length, 3, 'without a live socket the poll reads');
    await jobs.refreshJobs({ force: true });
    assert.equal(asked.at(-1), '/chat/threads/t/work?agents=0&known=j%3A1', 'a job just changed: the commands alone');
  } finally {
    Date.now = realNow;
  }
});

test('opening a subagent never puts an older read over the history a follow-up just changed', async () => {
  const root = S.root;
  const asked = [];
  Object.assign(S, { root: { querySelector: () => null }, agentsOpen: false, agentViewId: '', agentsViewGen: 0, agentRun: null, agentPollRequest: null, agentPendingEvents: [], agentBodyEl: null, agentLogEl: null });
  const view = createView(deps({ net: stub({ api: () => new Promise((resolve) => asked.push(resolve)) }), live: stub({ setAgentsOpen: () => { S.agentsOpen = true; } }), jobs: stub(), images: stub(), overlays: stub(), sync: stub() }));
  const read = (cursor, messages, live_start = null) => ({ id: 'c', message_id: 'm', event_cursor: cursor, status: 'running', message: {}, messages, live_start });
  const prompt = { role: 'user', content: 'inspect' };
  try {
    const opening = view.showAgent('c');
    const polling = view.pollAgentView();
    asked[1](read(20, [prompt, { role: 'assistant', content: 'R1' }, { role: 'user', content: 'and the lexer', fromParent: true }], { content: 2 }));
    await polling;
    asked[0](read(20, [prompt]));
    await opening;
    assert.deepEqual(S.agentRun.messages.map((row) => row.content), ['inspect', 'R1', 'and the lexer']);
    assert.deepEqual(S.agentRun.live_start, { content: 2 });
  } finally {
    Object.assign(S, { root, agentsOpen: false, agentViewId: '', agentRun: null });
  }
});

test('a continued subagent keeps its new output off its old reply until the restart is read', async () => {
  const applied = [];
  const apply = { applyProgressPayload: (msg, payload) => { if (payload.n) { applied.push(payload.n); msg.content = (msg.content || '') + payload.n; } } };
  const view = createView(deps({ sync: stub(apply), traces: stub(), live: stub(), jobs: stub(), images: stub(), overlays: stub() }));
  const event = (id, type, payload = {}) => ({ id, type, thread_id: 't', payload: { run_id: 'c', child_id: 'c', ...payload } });
  const old = { id: 'c', message_id: 'm', event_cursor: 10, status: 'completed', message: { content: 'R1' }, messages: [{ role: 'user', content: 'inspect' }] };
  const next = { ...old, event_cursor: 11, status: 'queued', message: { content: '' },
    messages: [...old.messages, { role: 'assistant', content: 'R1' }, { role: 'user', content: 'and the lexer', fromParent: true }] };
  baseState({ agentsOpen: true, agentViewId: 'c', agentRun: null, agentPendingEvents: [] });
  view.acceptAgentSnapshot({ ...old });
  const stream = makeStream({}, apply, { traces: stub({ runIsActive }) });
  await stream.receiveEvent(event(11, 'agent.resumed', { status: 'queued' }));
  await stream.receiveEvent(event(12, 'agent.progress', { n: 'T2' }));
  assert.deepEqual([applied, S.agentRun.message.content], [[], 'R1']);
  view.acceptAgentSnapshot({ ...next });
  assert.deepEqual([applied, S.agentRun.message.content, S.agentRun.event_cursor], [['T2'], 'T2', 12]);
  assert.deepEqual(S.agentRun.messages.map((row) => row.content), ['inspect', 'R1', 'and the lexer']);
  await stream.receiveEvent(event(13, 'agent.progress', { n: '+' }));
  assert.equal(S.agentRun.message.content, 'T2+', 'patches apply at once again');

  // The restart lands while the first read is still on its way.
  applied.length = 0;
  Object.assign(S, { agentRun: null, agentPendingEvents: [event(11, 'agent.started'), event(12, 'agent.progress', { n: 'T2' })] });
  view.acceptAgentSnapshot({ ...old, message: { content: 'R1' } });
  assert.deepEqual([applied, S.agentRun.message.content], [[], 'R1']);
  view.acceptAgentSnapshot({ ...next, message: { content: '' } });
  assert.equal(S.agentRun.message.content, 'T2');
  Object.assign(S, { agentsOpen: false, agentViewId: '', agentRun: null, agentPendingEvents: [] });
});

test('a subagent the user watched work sends the view back to main once it reported and its commands ended', (t) => {
  const root = S.root;
  t.after(() => { S.root = root; });
  Object.assign(S, { root: { classList: { toggle: noop } }, thread: null, agentsListEl: null, agentViewEl: null, agentLiveDock: null, agentsTimer: 0,
    agentsRows: [], jobsRows: [{ id: 'j', agent_run_id: 'c' }], agentsOpen: true, agentViewId: 'c', agentRun: { id: 'c', status: 'running' }, agentWatchedBusy: '' });
  const live = createLive({ artifacts: stub(), composer: stub(), context: stub(), images: stub(), net: stub(), overlays: stub(), perms: stub(), picker: stub({ heldHints: () => [] }),
    sidebar: stub(), traces: stub(), transcript: stub(), turns: stub(), ui: stub(), view: stub(),
    jobs: { jobsFor: (id) => S.jobsRows.filter((job) => job.agent_run_id === id), renderJobsList: noop } });
  live.leaveFinishedAgent(true);
  assert.equal(S.agentsOpen, true, 'still working');
  S.agentRun.status = 'completed';
  live.leaveFinishedAgent(true);
  assert.equal(S.agentsOpen, true, 'reported, but its command still runs');
  S.jobsRows = [];
  live.leaveFinishedAgent(false);
  assert.equal(S.agentsOpen, true, 'only a fresh read of the commands decides');
  live.leaveFinishedAgent(true);
  assert.deepEqual([S.agentsOpen, S.agentViewId], [false, '']);

  Object.assign(S, { agentsOpen: true, agentViewId: 'd', agentRun: { id: 'd', status: 'completed' }, agentWatchedBusy: '' });
  live.leaveFinishedAgent(true);
  assert.equal(S.agentsOpen, true, 'one opened after it finished stays on screen');
  Object.assign(S, { agentRun: { id: 'd', status: 'running' } });
  live.leaveFinishedAgent(true);
  S.agentRun.status = 'cancelled';
  live.leaveFinishedAgent(true);
  assert.equal(S.agentsOpen, true, 'so does one the user stopped');
});

test('the archive list loads when first needed, once, and again with every resync after that', async () => {
  global.WebSocket = class { constructor(url) { this.url = String(url); } close() {} send() {} };
  baseState({ currentId: '', cursor: 0, viewCursor: 0, socket: null, HEARTBEAT_MS: 35000, reconnectAttempt: 0, syncEpoch: 0, syncInitialized: false,
    archivedThreads: [] });
  const asked = [];
  const routes = { '/chat/sync': () => ({ cursor: 5, threads: [], projects: [], archived_counts: { chat: 2, project: 1 } }),
    '/chat/threads?archived=1': () => ({ archived: [{ id: 'a', updated_at: '2' }, { id: 'b', updated_at: '1' }] }) };
  const stream = makeStream({}, {}, { net: stub({ api: async (path) => { asked.push(path); return routes[path](); }, isLive: () => true }) });
  await stream.connectSync(true);
  assert.deepEqual(asked, ['/chat/sync'], 'the counts stand in for the list');
  assert.deepEqual([S.archiveLoaded, S.archivedCounts], [false, { chat: 2, project: 1 }]);
  await Promise.all([ensureArchive(), ensureArchive()]);
  assert.deepEqual(asked, ['/chat/sync', '/chat/threads?archived=1'], 'one load answers both');
  assert.deepEqual([S.archiveLoaded, S.archivedThreads.map((item) => item.id)], [true, ['a', 'b']]);
  await ensureArchive();
  await stream.connectSync(true);
  await tick();
  assert.deepEqual(asked.slice(2), ['/chat/sync', '/chat/threads?archived=1'], 'a list the page has is read again on resync');
});

test('a refused thread read reconnects instead of waiting on a socket that stays open', () => {
  let closed = 0;
  const gone = [];
  const status = createStatus(deps({ net: stub({ markDisconnected: () => { closed += 1; } }), sidebar: stub({ threadGone: (id) => gone.push(id) }) }));
  baseState();
  status.syncFailure(Object.assign(new Error('Request failed (500)'), { status: 500 }));
  assert.equal(closed, 1, 'the retry path (socket close, backoff) reads the thread again');
  status.syncFailure(Object.assign(new Error('Not found'), { status: 404 }));
  assert.deepEqual([closed, gone], [1, ['t']]);
});

test('a reconcile while a chat is opening is left to the open\'s catch-up read', async () => {
  const asked = [];
  const apply = createApply(deps({ net: stub({ api: async (path) => { asked.push(path); return { unchanged: true }; }, queuedParam: () => '', unpackThread: (data) => data }) }));
  baseState({ loading: true });
  await apply.reconcileThread();
  assert.deepEqual(asked, [], 'S.currentId is still the chat being left');
  S.loading = false;
  await apply.reconcileThread(true);
  assert.equal(asked.length, 1);
});

test('a snapshot after a lost transcript edit takes the settings it carries, unless they changed here', () => {
  const snapshot = { id: 't', revision: 4, event_cursor: 10, run: null, context: 'theirs', messages: [{ id: 'u', role: 'user', content: 'Hi' }] };
  for (const [settingsDirty, context] of [[false, 'theirs'], [true, 'mine']]) {
    baseState({ messages: [{ id: 'u', role: 'user', content: 'Hi' }], dirty: true, transcriptDirty: true, settingsDirty, threadContext: 'mine' });
    makeApply().acceptThread({ ...snapshot });
    assert.equal(S.threadContext, context);
    assert.equal(S.dirty, settingsDirty, 'only unsaved settings are saved again');
  }
});

test('a patch that does not fit leaves the message as it was', () => {
  baseState();
  const apply = makeApply();
  const msg = { id: 'm', role: 'assistant', content: 'Hel', reasoning: 'ab', segments: [{ type: 'content', text: 'Hel' }] };
  const patch = (extra) => ({ event: 'message.patch', content: { from: 3, text: 'lo' }, reasoning: { from: 2, text: 'c' }, ...extra });
  assert.throws(() => apply.applyFuseEvent(msg, patch({ reasoning: { from: 5, text: 'c' } })), { gap: true });
  assert.throws(() => apply.applyFuseEvent(msg, patch({ segments: { texts: [{ index: 1, from: 0, text: 'x' }] } })), { gap: true });
  assert.deepEqual([msg.content, msg.reasoning, msg.segments[0].text], ['Hel', 'ab', 'Hel']);
  apply.applyFuseEvent(msg, patch({ segments: { texts: [{ index: 0, from: 3, text: 'lo' }] } }));
  assert.deepEqual([msg.content, msg.reasoning, msg.segments[0].text], ['Hello', 'abc', 'Hello']);
});

test('a stopping run is healed only once stale, and the heal holds nothing queued', async () => {
  baseState();
  const fresh = new Date().toISOString();
  const stale = new Date(Date.now() - 3 * 60 * 1000).toISOString();
  let server = { status: 'running', cancel_requested: true, updated_at: fresh };
  const calls = [];
  const status = createStatus(deps({ apply: stub({ reconcileThread: async () => {} }),
    net: stub({ api: async (path, opts) => { calls.push(opts?.body || 'GET'); return path.endsWith('/cancel') ? {} : server; } }) }));
  status.healStuckRun({ id: 'r', status: 'running', cancel_requested: true, updated_at: fresh });
  await tick();
  assert.deepEqual(calls, [], 'a Stop in progress is the server\'s to finish');
  server = { ...server, updated_at: stale };
  status.healStuckRun({ id: 'r', status: 'running', cancel_requested: true, updated_at: stale });
  await tick();
  assert.deepEqual(calls, ['GET', JSON.stringify({ held_before: 0 })]);
});

test('an answered ask stays answered when an older read still lists it as waiting', () => {
  S.root = { querySelector: () => null };
  S.permCards = new Map();
  const perms = createPermQueue({ menu: stub(), net: stub(), sync: stub(), ui: stub() });
  const ask = { id: 'pa_1', kind: 'tool_permission', status: 'pending', expires_at: new Date(Date.now() + 60000).toISOString() };
  perms.upsertPermCard(ask);
  assert.equal(S.permCards.has('pa_1'), true);
  perms.upsertPermCard({ ...ask, status: 'allowed' });
  perms.seedPendingPermCards({ pending: [ask] });
  assert.equal(S.permCards.has('pa_1'), false);
});

test('acceptThread fast path records S.log._threadId and runTitleRegen pins its thread id', async () => {
  baseState({ currentId: 't1', messages: [{ id: 'u', role: 'user', content: 'Hi' }] });
  const hints = [];
  let release;
  const apply = createApply(deps({
    net: stub({
      requireLive: () => true,
      api: (url) => new Promise((r) => { release = () => r({ started: true, url }); }),
    }),
    picker: stub({ holdHint: (k) => hints.push(k) }),
    transcript: stub({ captureThreadViewport: () => ({}), visibleRecaps: () => [], viewMessages: () => S.messages }),
  }));
  apply.acceptThread({ id: 't1', revision: 4, event_cursor: 10, run: null, messages: [{ id: 'u', role: 'user', content: 'Hi' }] });
  assert.equal(S.log._threadId, 't1');
  const pending = apply.runTitleRegen();
  S.currentId = 't2';
  release();
  await pending;
  assert.deepEqual(hints, ['title:t1']);
});

test('saving settings while a private catalog loads preserves the stored model and effort', async () => {
  baseState({ currentId: 't', serverRevision: 3, revision: 1, saveChain: Promise.resolve(),
    modelId: '', config: { models_refreshing: true }, dirty: true, settingsDirty: true, threadContext: 'note' });
  let patch;
  const persist = createPersist(deps({
    net: stub({ isLive: () => true, api: async (_, opts) => { patch = JSON.parse(opts.body); return { revision: 4 }; } }),
    panels: stub({ enabledTools: () => [] }),
  }));
  await persist.flushSave();
  assert.equal(patch.context, 'note');
  assert.equal('model' in patch || 'reasoning_effort' in patch, false);
});

test('persist retries a 409 settings-only save once, clears pendingCreate on 4xx, clears settingsDirty on 404, and saves history stacks', async () => {
  baseState({
    currentId: 't', serverRevision: 3, historyRevision: 3, revision: 1,
    saveChain: Promise.resolve(), undoStack: [[{ id: 'u' }]], redoStack: [],
  });
  let patches = 0;
  let savedStacks = 0;
  const persist = createPersist(deps({
    net: stub({
      isLive: () => true,
      api: async (url, opts) => {
        if (opts.method === 'PATCH') {
          patches += 1;
          if (patches === 1) throw Object.assign(new Error('Conflict'), { status: 409 });
          return { id: 't', revision: 5 };
        }
        if (opts.method === 'POST') throw Object.assign(new Error('Bad request'), { status: 400 });
        return {};
      },
    }),
    apply: stub({ reconcileThread: async () => { S.serverRevision = 4; S.historyRevision = 4; } }),
    panels: stub({ enabledTools: () => [] }),
    sidebar: stub({
      bindCreatePayload: (p) => p,
      saveHistoryStacks: () => { savedStacks += 1; },
      threadGone: noop,
    }),
  }));
  S.dirty = true;
  S.settingsDirty = true;
  await persist.flushSave();
  assert.equal(patches, 2);
  assert.equal(S.dirty, false);
  assert.equal(S.settingsDirty, false);
  assert.equal(S.historyRevision, 5);
  assert.equal(savedStacks, 1);

  baseState({ currentId: null, messages: [{ id: 'u', role: 'user', content: 'Hi' }], saveChain: Promise.resolve(), dirty: true, settingsDirty: true, pendingCreate: null });
  await assert.rejects(() => persist.flushSave(), { status: 400 });
  assert.equal(S.pendingCreate, null);

  baseState({ currentId: 'gone', serverRevision: 1, saveChain: Promise.resolve() });
  const persist404 = createPersist(deps({
    net: stub({ isLive: () => true, api: async () => { throw Object.assign(new Error('Gone'), { status: 404 }); } }),
    panels: stub({ enabledTools: () => [] }),
  }));
  S.dirty = true;
  S.settingsDirty = true;
  S.transcriptDirty = true;
  await persist404.flushSave();
  assert.equal(S.dirty, false);
  assert.equal(S.settingsDirty, false);
});

test('setRunning releases a stop hint when the run is active but no longer stopping', () => {
  baseState({ activeRun: { id: 'r1', status: 'running', cancel_requested: false }, stoppingRunId: '' });
  const released = [];
  global.document = { body: { classList: { toggle: noop } } };
  try {
    const status = createStatus(deps({
      picker: stub({ heldHints: () => ['stop:r1'], releaseHint: (k) => released.push(k) }),
      sidebar: stub({ threadById: () => null }),
    }));
    status.setRunning(false);
    assert.deepEqual(released, ['stop:r1']);
  } finally {
    delete global.document;
  }
});

test('dismissing a suggestion hides it only for that reply id', () => {
  baseState({
    messages: [{ id: 'a1', role: 'assistant', content: 'Done' }],
    threadRecaps: [{ anchor_id: 'a1', next: ['Yes'] }],
    suggestionsEnabled: true,
    suggestionHidden: '',
    pendingAttachments: [],
    input: { value: '', placeholder: 'Ask', dataset: {} },
    form: null,
  });
  S.log.querySelectorAll = () => [];
  const paint = createPaint(deps({}));
  paint.syncSuggestion();
  assert.equal(S.suggestion, 'Yes');
  paint.hideSuggestion();
  assert.equal(S.suggestion, '');
  S.messages.push({ id: 'a2', role: 'assistant', content: 'Next' });
  S.threadRecaps = [{ anchor_id: 'a2', next: ['Yes'] }];
  paint.syncSuggestion();
  assert.equal(S.suggestion, 'Yes');
});

test('a live reply that ends earlier work repaints only the turns that show it, once', async () => {
  const drawn = [];
  const el = (msg) => ({ dataset: { messageId: msg.id }, children: [], classList: { contains: (name) => name === 'is-' + msg.role }, hasAttribute: () => false,
    replaceWith(fresh) { S.log.children[S.log.children.indexOf(this)] = fresh; } });
  const ui = stub({ updateAssistant: (article, msg) => { drawn.push(msg.id); article._paintKey = null; return true; },
    renderUser: (msg) => { drawn.push(msg.id); return el(msg); }, visibleAssistantError: () => '' });
  const wake = '<command_result id="j" state="completed">\nhost: a command: make\nexit_code: 0\nduration_ms: 9\n\nok\n</command_result>';
  const launch = (id, job) => ({ id, name: 'run_terminal_command', command_id: job, background: true, status: 'done', state: 'running' });
  const live = { id: 'a3', role: 'assistant', content: '', tools: [] };
  baseState({ messages: [{ id: 'a1', role: 'assistant', content: '', tools: [launch('l1', 'j')] }, { id: 'u', role: 'user', auto: true, content: wake },
    { id: 'a2', role: 'assistant', content: '', tools: [launch('l2', 'k')] }, live], stickToBottom: true, threadRecaps: [], toolGestureOwner: null, root: { classList: { contains: (name) => name === 'is-active' } } });
  const paint = createPaint(deps({ ui, images: stub(), traces: stub({ runIsActive, tracesSig: JSON.stringify }) }));
  S.log.children = S.messages.map((msg, i) => (msg.role === 'user' ? drawUser(ui, msg, i) : el(msg)));
  Object.defineProperty(S.log, 'lastElementChild', { get: () => S.log.children.at(-1) });
  S.messages.forEach((msg, i) => msg.role === 'assistant' && paint.syncAssistant(S.log.children[i], msg, false));
  global.requestAnimationFrame = (run) => run();
  const frame = async () => { await tick(); drawn.length = 0; paint.schedulePaintLast(); return drawn.join(); };
  try {
    assert.equal(await frame(), 'a3');
    live.tools.push({ id: 'w', name: 'get_command_output', command_id: 'k', status: 'done', state: 'completed', output: 'ok' });
    assert.equal(await frame(), 'a3,a2');
    assert.equal(await frame(), 'a3');
    S.messages[0].tools.push({ id: 'w0', name: 'get_command_output', command_id: 'j', status: 'done', state: 'completed', output: 'ok' });
    assert.equal(await frame(), 'a3,a1,u', 'a wake whose result an earlier wait now shows');
    assert.equal(await frame(), 'a3');
  } finally {
    delete global.requestAnimationFrame;
  }
});
