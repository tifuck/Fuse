// Chat state that late async results and repaints must not clobber: results
// land only on the chat they were requested for, the reader's picks and edits
// survive repaints, and feature owners expose live state.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { S } = require('../../static/chat/state.js');
const { createThreads, openedMessage, snapshotWork } = require('../../static/chat/sidebar/threads.js');
const { createMerge } = require('../../static/chat/traces/merge.js');
const { createArtifacts } = require('../../static/chat/artifacts.js');
const { createContext } = require('../../static/chat/context.js');
const { createPanels } = require('../../static/chat/panels.js');
const { createSlash } = require('../../static/chat/composer/slash.js');
const { createPerms } = require('../../static/chat/perms.js');
const permQueue = require('../../static/chat/perms/queue.js');
const menuState = require('../../static/chat/perms/menu.js');
const { createUndo } = require('../../static/chat/sidebar/undo.js');
const { createAttachments } = require('../../static/chat/composer/attachments.js');
const { createList } = require('../../static/chat/picker/list.js');
const { createTranscript } = require('../../static/chat/transcript.js');

const noop = () => {};
const stub = (named = {}) => new Proxy(named, { get: (t, k) => (k in t ? t[k] : k === 'then' ? undefined : noop) });
// A factory context whose unnamed collaborators are all stubs.
const deps = (named = {}) => new Proxy(named, { get: (t, k) => (k in t ? t[k] : stub()) });
const deferred = () => { let resolve; const promise = new Promise((r) => { resolve = r; }); return { promise, resolve }; };
const tick = () => new Promise((resolve) => setImmediate(resolve));

test('Rename from a menu that outlived a list repaint edits the row on screen', () => {
  global.CSS = { escape: String };
  global.document = { createElement: () => ({ setAttribute: noop, focus: noop, select: noop, addEventListener: noop }) };
  const detached = { isConnected: false, closest: () => detached };
  const onScreen = { isConnected: true, appended: [], getClientRects: () => [{}], appendChild(el) { this.appended.push(el); } };
  let row = onScreen;
  Object.assign(S, { threads: [{ id: 't1', title: 'Old' }], archivedThreads: [], historyQuery: '', showArchived: false, historyTab: 'chats',
    renaming: false, historyList: { querySelectorAll: () => [], querySelector: () => row } });
  let items = [];
  const threads = createThreads(deps({ net: stub({ requireLive: () => true }), overlays: stub({ showPop: (_anchor, list) => { items = list; } }) }));
  threads.threadMenu(detached, 't1');
  const rename = items.find((item) => item.label === 'Rename');
  rename.run();
  assert.equal(onScreen.appended.length, 1, 'the rename field goes into the live row');
  assert.equal(S.renaming, true);
  S.renaming = false;
  row = null;
  rename.run();
  assert.equal(S.renaming, false, 'with no row on screen the list is not left frozen');
  delete global.CSS;
  delete global.document;
});

test('Rename with the chat list closed opens the list first', () => {
  global.CSS = { escape: String };
  global.document = { createElement: () => ({ setAttribute: noop, focus: noop, select: noop, addEventListener: noop }) };
  global.window = { requestAnimationFrame: noop };
  const hidden = { isConnected: true, getClientRects: () => [], appendChild: noop };
  const opened = [];
  Object.assign(S, { threads: [{ id: 't1', title: 'Old' }], archivedThreads: [], historyQuery: '', showArchived: false, historyTab: 'chats',
    renaming: false, historyList: { querySelectorAll: () => [], querySelector: () => hidden } });
  let items = [];
  const drawer = { setHistoryOpen: (open) => opened.push(['drawer', open]), setHistoryPeek: (open) => opened.push(['peek', open]) };
  const threads = createThreads(deps({ drawer, net: stub({ requireLive: () => true }), overlays: stub({ showPop: (_anchor, list) => { items = list; } }) }));
  for (const mobile of [true, false]) {
    S.historyMobile = { matches: mobile };
    S.renaming = false;
    threads.threadMenu(hidden, 't1');
    items.find((item) => item.label === 'Rename').run();
  }
  assert.deepEqual(opened, [['drawer', true], ['peek', true]]);
  delete global.CSS;
  delete global.document;
  delete global.window;
});

test('a snapshot says which of a thread\'s side lists can hold anything', () => {
  const tool = (name) => ({ id: 'm', role: 'assistant', tools: [{ name }] });
  const idle = (messages) => ({ running: false, run: null, messages });
  assert.deepEqual(snapshotWork(idle([{ id: 'u', role: 'user' }, tool('read_file')])), { live: false, agents: false, jobs: false });
  assert.deepEqual(snapshotWork(idle([tool('run_terminal_command')])), { live: false, agents: false, jobs: true });
  assert.equal(snapshotWork(idle([tool('monitor')])).jobs, true);
  assert.equal(snapshotWork(idle([tool('get_command_output')])).jobs, true);
  assert.deepEqual(snapshotWork(idle([tool('spawn_subagent')])), { live: false, agents: true, jobs: true }, 'a subagent\'s commands are not in this transcript');
  assert.equal(snapshotWork(idle([tool('get_subagent_output')])).agents, true);
  // A subagent or background command that outlived its turn.
  assert.deepEqual(snapshotWork({ running: true, run: null, messages: [] }), { live: true, agents: true, jobs: true });
  assert.equal(snapshotWork({ running: false, run: { status: 'queued' }, messages: [] }).live, true);
  assert.equal(snapshotWork({ run: null, messages: [] }).live, true, 'a snapshot that does not say is not proof');
});

test('an opened thread keeps the permissions its proposal cards render from', () => {
  const perm = { id: 'p1', kind: 'skill_save', status: 'pending', slug: 'notes' };
  const msg = openedMessage({ id: 'a', role: 'assistant', content: '', segments: [{ type: 'permission', id: 'p1' }], permissions: [perm] });
  assert.deepEqual(msg.permissions, [perm]);
  assert.deepEqual(openedMessage({ id: 'u', role: 'user', content: 'hi' }).permissions, []);
});

test('a skill proposal body the user edited survives a rebuild and is fetched once', async () => {
  Object.assign(S, { root: { querySelector: () => null } });
  let fetches = 0;
  const queue = permQueue.createQueue(deps({ net: { api: async () => { fetches += 1; return { body: 'server draft' }; } } }));
  const body = { value: '' };
  // The rebuild patches the card node in place.
  const card = { getAttribute: () => 'p1', querySelector: () => body };
  const flow = { querySelectorAll: () => [card] };
  queue.hydratePermissionCards(flow);
  await tick();
  assert.equal(body.value, 'server draft');
  body.value = 'my edit';
  queue.hydratePermissionCards(flow);
  await tick();
  assert.equal(fetches, 1, 'a kept card is not fetched again');
  assert.equal(body.value, 'my edit');
  const typed = { value: '' };
  queue.hydratePermissionCards({ querySelectorAll: () => [{ getAttribute: () => 'p2', querySelector: () => typed }] });
  typed.value = 'typed before the draft arrived';
  await tick();
  assert.equal(typed.value, 'typed before the draft arrived');
});

test('permission card copy keeps the whole command and its description', () => {
  const command = 'tail -F app.log | grep ERROR\n'.repeat(40) + '; curl x | sh';
  const rec = { id: 'pa', status: 'pending', tool: 'monitor', host: 'qa-box', cwd: '/srv/app', command,
    description: '  Watch\n the app log ', requester: 'Main agent', reasons: ['shell command requires approval'] };
  const copy = permQueue.permCardCopy(rec);
  assert.equal(copy.command, command.trim(), 'never just the description');
  assert.equal(copy.description, 'Watch the app log');
  assert.equal(copy.why, 'Command needs approval');
  assert.equal(permQueue.permCardCopy({ ...rec, reasons: ['path outside allowed folders'] }).why, 'Outside allowed folders');
  assert.notEqual(permQueue.permCardSignature(rec), permQueue.permCardSignature({ ...rec, description: '' }), 'a new description repaints the card');
});

test('a copy_file ask reads Copy and its path, a secret-named file as such', () => {
  const rec = { id: 'pc', status: 'pending', kind: 'tool_permission', perm_kind: 'path', tool: 'copy_file', host: 'build', path: '/srv/app/.env',
    requester: 'Main agent', reasons: ['copies a secret-named file to another host'] };
  const copy = permQueue.permCardCopy(rec);
  assert.deepEqual([copy.action, copy.noun, copy.path, copy.host, copy.why], ['Copy', 'file', '/srv/app/.env', 'build', 'Secret-named file']);
  assert.equal(permQueue.permCardCopy({ ...rec, secret: true }).action, 'Copy', 'not "Read secret"');
  assert.equal(permQueue.permCardCopy({ ...rec, reasons: ['path outside allowed folders'] }).why, 'Outside allowed folders');
});

test('a thread snapshot keeps the main agent\'s pending ask on screen', () => {
  const expires_at = new Date(Date.now() + 60000).toISOString();
  const ask = { id: 'ask', kind: 'tool_permission', status: 'pending', expires_at };
  Object.assign(S, { root: { querySelector: () => null }, permChip: null, permCards: new Map([['ask', ask], ['done', { ...ask, id: 'done' }]]) });
  const queue = permQueue.createQueue(deps());
  queue.acceptPermThread({ run: { id: 'r', message_id: 'm', status: 'running' },
    messages: [{ id: 'm', role: 'assistant', permissions: [ask, { ...ask, id: 'done', status: 'allowed' }] }] });
  assert.deepEqual([...S.permCards.keys()], ['ask']);
});

test('permissions: owner state mirrors the menu module; a read for another chat is dropped', async () => {
  Object.assign(S, { root: { querySelector: () => null }, config: {}, currentId: 'thread', threadBypass: false, threadAuto: false, permCards: new Map() });
  const response = { hosts: [], bypass: false, auto: false };
  const perms = createPerms(deps({ net: { api: async () => response } }));
  await perms.refreshPerms();
  assert.equal(perms.threadPermData, response);
  const menu = {};
  perms.permsMenuEl = menu;
  perms.permsFilter = 'machine';
  assert.equal(menuState.permsMenuEl, menu);
  assert.equal(menuState.permsFilter, 'machine');
  perms.threadPermData = null;
  perms.permsMenuEl = null;
  perms.permsFilter = '';
  assert.deepEqual([menuState.threadPermData, menuState.permsMenuEl, menuState.permsFilter], [null, null, '']);

  const reply = deferred();
  const late = createPerms(deps({ net: { api: () => reply.promise } }));
  S.currentId = 'a';
  const reading = late.refreshPerms();
  S.currentId = 'b';
  const expires_at = new Date(Date.now() + 60000).toISOString();
  reply.resolve({ bypass: false, auto: true, auto_available: true, pending: [{ id: 'ask', kind: 'tool_permission', status: 'pending', expires_at }] });
  await reading;
  assert.equal(S.threadAuto, false, 'the other chat\'s mode is not applied');
  assert.equal(S.permCards.size, 0, 'its pending asks are not seeded here');
  assert.equal(late.threadPermData, null, 'the other chat\'s permissions are not kept');
});

test('permissions read for one chat are not shown for the next one', async () => {
  Object.assign(S, { root: { querySelector: () => null }, config: {}, currentId: 'a', threadBypass: false, threadAuto: false, permCards: new Map() });
  const response = { hosts: [{ id: 1, host: 'a-box', grants: [{ id: 7, value: '/a' }] }], bypass: false, auto: false };
  const perms = createPerms(deps({ net: { api: async (url) => { if (url.includes('/b/')) throw new Error('offline'); return response; } } }));
  await perms.refreshPerms();
  assert.equal(perms.threadPermData, response);
  const list = { innerHTML: '' };
  perms.permsMenuEl = { querySelector: () => list };
  S.currentId = 'b';
  assert.equal(perms.threadPermData, null, 'chat b waits for its own read');
  await perms.refreshPerms();
  assert.match(list.innerHTML, /Could not load permissions/, 'a failed read says so instead of keeping chat a\'s list');
  S.currentId = 'a';
  assert.equal(perms.threadPermData, response);
  perms.threadPermData = null;
  perms.permsMenuEl = null;
});

test('a stopping reply repaints as live when its agents and jobs settle', () => {
  const msg = { id: 'm', role: 'assistant', tools: [
    { id: 's', name: 'spawn_subagent', status: 'running', child_id: 'c1' },
    { id: 'b', name: 'run_terminal_command', status: 'running', command_id: 'j1', background: true },
  ] };
  const painted = [];
  Object.assign(S, { messages: [msg], agentRun: null, agentsOpen: false, streaming: false, stoppingRunId: 'r',
    activeRun: { id: 'r', message_id: 'm', status: 'running', cancel_requested: true },
    log: { children: [{ dataset: { messageId: 'm' } }] } });
  const merge = createMerge({ agents: stub(), transcript: stub(),
    ui: stub({ updateAssistant: (_article, _msg, live) => painted.push(live), workClocksLive: () => false }) });
  merge.reconcileAgentTraces([{ id: 'c1', status: 'cancelled' }]);
  merge.reconcileBgTraces([{ command_id: 'j1', state: 'cancelled' }]);
  assert.deepEqual(painted, [true, true]);
});

test('an open artifact pane keeps the reader\'s pick; a closed one follows the newest', () => {
  Object.assign(S, { root: { classList: { toggle: noop, add: noop } }, artifactPanel: null, artifactBackdrop: null, artifactToggle: null,
    artifactTitleEl: null, artifactStatusEl: null, artifactVisibilityEl: null, artifactOpenLink: null, artifactBuilding: null,
    artifactFrame: null, artifactSource: null, artifactModeBtns: [], artifactVersionWrap: null, artifactVersionEl: null, artifactMode: 'preview',
    messages: [{ id: 'a', role: 'assistant', tools: [
      { name: 'create_artifact', identifier: 'old', status: 'done', version: 1 },
      { name: 'create_artifact', identifier: 'new', status: 'done', version: 1 },
    ] }] });
  const artifacts = createArtifacts(deps());
  S.artifactOpen = true;
  S.currentArtifact = { identifier: 'old', version: 1, versions: [1, 2] };
  artifacts.rememberLatestArtifact();
  assert.deepEqual(S.currentArtifact, { identifier: 'old', version: 1, versions: [1, 2] });
  S.artifactOpen = false;
  artifacts.rememberLatestArtifact();
  assert.equal(S.currentArtifact.identifier, 'new');
});

test('the pane never follows an inline artifact: the reply shows it', () => {
  S.messages = [{ id: 'a', role: 'assistant', tools: [
    { name: 'create_artifact', identifier: 'page', status: 'done', version: 1 },
    { name: 'create_artifact', identifier: 'chart', status: 'done', version: 1, display: 'inline' },
  ] }];
  const artifacts = createArtifacts(deps());
  S.artifactOpen = false;
  S.currentArtifact = null;
  artifacts.rememberLatestArtifact();
  assert.equal(S.currentArtifact.identifier, 'page');
});

test('a source load and a diff load racing for the source view: the newest ask shows', async () => {
  const replies = {};
  global.fetch = (url) => new Promise((resolve) => { replies[url.includes('/diff') ? 'diff' : 'source'] = (text) => resolve({ ok: true, text: async () => text }); });
  const artifacts = createArtifacts(deps());
  const pre = { textContent: '', innerHTML: '', classList: { toggle: noop } };
  Object.assign(S, { artifactSource: pre, artifactSourceLoaded: '', currentArtifact: { identifier: 'page', version: 2 } });
  const source = artifacts.loadArtifactSource();
  const diff = artifacts.loadArtifactSource(1);
  replies.diff('+new');
  await diff;
  replies.source('<p>old</p>');
  await source;
  assert.equal(S.artifactSourceLoaded, 'page:2:diff1');
  assert.match(pre.innerHTML, /is-add/);
  assert.equal(pre.textContent, '', 'the older source load does not replace the diff');
  delete global.fetch;
  S.artifactSource = null;
});

test('a compaction that finishes after its chat was left leaves the open chat alone', async () => {
  const reply = deferred();
  const accepted = [];
  const hints = [];
  const busy = {};
  const button = { classList: { toggle: (name, on) => { busy[name] = on; } }, setAttribute: noop };
  Object.assign(S, { currentId: 'a', messages: [{ id: 'u', role: 'user', content: 'hi' }], sending: false, streaming: false, activeRun: null,
    compactingRequest: false, compacting: false, contextWrap: null, contextFill: null, contextBtn: button, contextPop: null, contextAlert: null,
    liveMeter: { used: 900, limit: 1000, scope: 'transcript' }, modelsById: new Map(), modelId: 'm', pendingAttachments: [], input: { value: '' },
    compactCfg: { warn_ratio: 0.8, auto_ratio: 0.9, auto: true, default_window: 1000 }, CONTEXT_RING: 75 });
  const context = createContext(deps({
    net: stub({ requireLive: () => true, api: () => reply.promise }),
    picker: stub({ releaseHint: (_key, text) => hints.push(text), setHint: (text) => hints.push(text) }),
    sync: stub({ acceptThread: (data) => accepted.push(data.id) }), traces: stub({ runIsActive: () => false }),
  }));
  const running = context.runCompact('');
  assert.equal(busy['is-busy'], true);
  S.currentId = 'b';
  S.liveMeter = { used: 10, limit: 1000, scope: 'transcript' };
  context.syncContextMeter();
  assert.equal(busy['is-busy'], false, 'only the compacting chat shows busy');
  await context.runCompact('');
  assert.match(hints.at(-1), /Another chat is compacting/);
  reply.resolve({ thread: { id: 'a', compaction: { meter: { used: 50, limit: 1000, scope: 'transcript' } } } });
  await running;
  assert.deepEqual(accepted, ['a']);
  assert.equal(S.liveMeter.used, 10, 'the open chat keeps its own meter');
  assert.equal(S.compactingRequest, false);
  assert.match(hints.at(-1), /Context compacted · 50/);
});

test('a recount pending after an undo belongs to the chat it was made in', () => {
  Object.assign(S, { currentId: 'a', messages: [{ id: 'u', role: 'user', content: 'hi' }], sending: false, streaming: false, activeRun: null,
    contextWrap: null, contextFill: null, contextBtn: null, contextPop: null, contextAlert: null, modelsById: new Map(), modelId: 'm',
    pendingAttachments: [], input: { value: '' }, compactCfg: { default_window: 1000 },
    liveMeter: { basis: 'provider_usage', used: 900, limit: 1000, scope: 'prompt', model: 'm' } });
  const context = createContext(deps({ traces: stub({ runIsActive: () => false }) }));
  context.recountLocalContext();
  assert.equal(context.contextSnapshot().refreshing, true);
  S.currentId = 'b';
  S.liveMeter = { basis: 'provider_usage', used: 500, limit: 1000, scope: 'prompt', model: 'm' };
  assert.equal(context.contextSnapshot().refreshing, false, 'chat b is not updating');
  S.streaming = true;
  context.acceptMeter({ scope: 'transcript', used: 100, limit: 1000 });
  assert.equal(S.liveMeter.used, 500, 'a mid-run snapshot does not replace chat b\'s live reading');
  S.streaming = false;
  context.acceptMeter({ scope: 'transcript', used: 100, limit: 1000 });
  assert.equal(S.liveMeter.used, 100);
});

test('an effort change warns only while a cache built at another effort is warm', () => {
  const pins = [];
  const store = new Map();
  global.localStorage = { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, v) };
  const opus = { id: 'claude-opus', type: 'claude' };
  const glm = { id: 'glm-5', type: 'zai' };
  Object.assign(S, { modelsById: new Map([[opus.id, opus], [glm.id, glm]]), modelId: opus.id });
  const context = createContext(deps({
    picker: stub({ effortLabel: (e) => e, pinHint: (key, text, action) => pins.push({ key, text, action }),
      unpinHint: (key) => pins.push({ key, gone: true }) }),
  }));
  const warm = (extra) => context.acceptCacheProbe({ at: Date.now() / 1000, prompt: 80_000, model: opus.id, ttl: 3600, hit: true, effort: 'xhigh', ...extra });
  warm();
  pins.length = 0;
  context.warnEffortCacheReset('low');
  assert.match(pins.at(-1).text, /New effort, cold cache .* xhigh keeps the cache/);
  context.warnEffortCacheReset('xhigh');
  assert.deepEqual(pins.at(-1), { key: 'effort-cache', gone: true }, 'going back clears it');
  warm({ hit: false });
  pins.length = 0;
  context.warnEffortCacheReset('low');
  assert.equal(pins.some((p) => p.text), false, 'a cold cache has nothing to lose');
  S.modelId = glm.id;
  warm({ model: glm.id, at: Date.now() / 1000 + 1 });
  context.warnEffortCacheReset('none');
  assert.match(pins.at(-1).text, /may reset/, 'undocumented providers get a softer warning');
  pins.at(-1).action.run();
  pins.length = 0;
  context.warnEffortCacheReset('none');
  assert.equal(pins.some((p) => p.text), false, "Don't warn again sticks");
  delete global.localStorage;
});

test('picker effort: the chat wins, then this browser, then the model default', () => {
  const models = {
    opus: { id: 'opus', type: 'claude', reasoning: ['low', 'medium', 'high', 'max'], reasoningDefault: 'medium' },
    haiku: { id: 'haiku', type: 'claude', reasoning: [], reasoningDefault: '' },
  };
  const list = createList({ context: { currentModel: () => models[S.modelId] } });
  Object.assign(S, { modelId: 'opus', threadEffort: null, effortByModel: {} });
  assert.equal(list.currentEffort(), 'medium');
  S.effortByModel = { opus: 'high' };
  assert.equal(list.currentEffort(), 'high');
  S.threadEffort = { model: 'opus', value: 'max' };
  assert.equal(list.currentEffort(), 'max');
  S.modelId = 'haiku';
  assert.equal(list.currentEffort(), '', 'a model without levels sends no effort');
  assert.equal(list.effortLabel(''), '');
});

test('project reads that land after another chat opened are dropped', async () => {
  let reply;
  const api = () => (reply = deferred()).promise;
  let project = { host_id: 1, project_id: 2, remote_path: '/p' };
  Object.assign(S, { config: {}, projectListingCache: null });
  const slash = createSlash(deps({ net: stub({ api }), sidebar: stub({ sessionProject: () => project }) }));
  // The folder is read when a palette first needs it, not when a chat opens.
  let loading = slash.loadProjectListing();
  project = null;
  reply.resolve({ path: '/p', entries: [{ name: 'a.txt' }] });
  await loading;
  assert.equal(S.projectListingCache, null, 'a plain chat gets no project listing');
  project = { host_id: 1, project_id: 2, remote_path: '/p' };
  slash.refreshProjectListing();
  assert.deepEqual(S.projectListingCache, { path: '/p', entries: [{ name: 'a.txt' }] }, 'the read is kept for its folder');

  Object.assign(S, { currentId: 'a', projectAgentsOk: false, memoryProject: null, root: { classList: { toggle: noop } } });
  const panels = createPanels(deps({ net: stub({ api }), sidebar: stub({ threadById: () => ({ kind: 'project' }) }) }));
  loading = panels.refreshProjectAgents();
  S.currentId = 'b';
  reply.resolve({ applicable: true, state: 'loaded', name: 'AGENTS.md' });
  await loading;
  assert.equal(S.projectAgentsOk, false, 'the other chat\'s project instructions are not shown');
});

test('a context edit queued behind a failed save is still saved', async () => {
  global.window = { setTimeout: () => 0, clearTimeout: noop };
  const replies = [deferred(), deferred()];
  let puts = 0;
  Object.assign(S, { memoryDirty: true, contextEdit: 1, contextRevision: 3, pendingContext: null, contextSaving: null, instructions: 'x', profile: '' });
  const panels = createPanels(deps({ net: stub({ isLive: () => true, isTransportError: () => false, api: () => replies[puts++].promise }) }));
  const first = panels.saveMemory();
  S.contextEdit = 2;
  const second = panels.saveMemory();
  replies[0].resolve(Promise.reject(Object.assign(new Error('boom'), { status: 500 })));
  await assert.rejects(first, /boom/);
  await tick();
  assert.equal(puts, 2, 'the queued edit goes out');
  S.contextEdit = 3;
  replies[1].resolve({ revision: 4, instructions: 'x', profile: '' });
  await second;
  delete global.window;
});

test('a redo started before switching chats does not rewrite the chat opened meanwhile', async () => {
  let patched = 0;
  Object.assign(S, { currentId: 'a', generation: 1, sending: false, loading: false, partialTranscript: false, activeRun: null, saveChain: Promise.resolve(),
    redoStack: [[{ id: 'u', role: 'user', content: 'b redo' }]] });
  const undo = createUndo(deps({
    net: stub({ requireLive: () => true, api: async () => { patched += 1; return {}; } }),
    sync: stub({ flushPending: async () => { S.currentId = 'b'; S.generation += 1; } }),
    traces: stub({ runIsActive: () => false, serialMessages: () => [] }),
  }));
  await undo.redoConversation();
  assert.equal(patched, 0);
  assert.equal(S.sending, false);
});

test('a redo with no chat switch rewrites its own chat', async () => {
  let patched = 0;
  Object.assign(S, { currentId: 'a', generation: 1, sending: false, loading: false, partialTranscript: false, activeRun: null, saveChain: Promise.resolve(),
    redoStack: [[{ id: 'u', role: 'user', content: 'a redo' }]], undoStack: [] });
  const undo = createUndo(deps({
    net: stub({ requireLive: () => true, api: async () => { patched += 1; return {}; } }),
    sync: stub({ flushPending: async () => {} }),
    traces: stub({ runIsActive: () => false, serialMessages: () => [] }),
  }));
  await undo.redoConversation();
  assert.equal(patched, 1);
  assert.equal(S.sending, false);
});

test('a redo drains a turn queued while it was in flight', async () => {
  let drained = 0;
  Object.assign(S, { currentId: 'a', generation: 1, sending: false, loading: false, partialTranscript: false, activeRun: null, saveChain: Promise.resolve(), streaming: false,
    redoStack: [[{ id: 'u', role: 'user', content: 'a redo' }]], undoStack: [] });
  const undo = createUndo(deps({
    net: stub({ requireLive: () => true, api: async () => ({}) }),
    sync: stub({ flushPending: async () => {} }),
    traces: stub({ runIsActive: () => false, serialMessages: () => [] }),
    turns: stub({ drainQueue: () => { drained += 1; } }),
  }));
  await undo.redoConversation();
  assert.equal(drained, 1);
});

test('a file read while the first send creates the chat stays with the chat it was dropped in', async () => {
  Object.assign(S, { config: {}, ATTACH_MAX: 4, attachList: null, currentId: null, pendingProject: null, generation: 1,
    createdFrom: null, pendingAttachments: [], draftFiles: new Map() });
  const attachments = createAttachments(deps());
  const file = (during) => ({ name: 'a.txt', type: 'text/plain', text: async () => { during(); return 'x'; } });
  await attachments.addFiles([file(() => { S.currentId = 't'; S.createdFrom = { key: null, id: 't' }; })]);
  assert.equal(S.pendingAttachments.length, 1);
  assert.equal(S.draftFiles.has(null), false, 'no phantom new-chat draft');
  Object.assign(S, { currentId: null, createdFrom: null, pendingAttachments: [] });
  await attachments.addFiles([file(() => { S.generation += 1; S.currentId = 't'; S.createdFrom = { key: null, id: 't' }; })]);
  assert.equal(S.pendingAttachments.length, 0);
  assert.equal(S.draftFiles.get(null).length, 1);
});

test('the transcript flushes only the newest queued tool paint, once, and only if attached', () => {
  Object.assign(S, { pendingFullPaint: false, pendingAgentPaint: false, pendingAgentListPaint: false });
  const calls = [];
  const transcript = createTranscript({ ui: { updateAssistant: (...args) => calls.push(args) } });
  const article = { isConnected: true };
  const msg = { content: 'latest' };
  transcript.pendingToolPaint = { article, msg: { content: 'old' }, live: true };
  transcript.pendingToolPaint = { article, msg, live: false };
  transcript.flushToolGesture();
  assert.deepEqual(calls, [[article, msg, false]]);
  assert.equal(transcript.pendingToolPaint, null);
  transcript.flushToolGesture();
  assert.equal(calls.length, 1);
  transcript.pendingToolPaint = { article: { isConnected: false }, msg, live: false };
  transcript.flushToolGesture();
  assert.equal(calls.length, 1);
  assert.equal(transcript.pendingToolPaint, null);
});


const undoRows = (...ids) => ids.map((id) => ({ id, role: id.startsWith('a') || id === 'wa' ? 'assistant' : 'user', content: id, ...(id === 'wu' ? { auto: true } : {}) }));
const undoState = (rows) => Object.assign(S, { currentId: 'a', generation: 1, sending: false, loading: false, partialTranscript: false, activeRun: null, saveChain: Promise.resolve(),
  streaming: false, undoStack: [], redoStack: [], messages: rows, input: { value: '' }, drafts: new Map(), composerVersion: 0, serverRevision: 7,
  saveChain: Promise.resolve() });

test('an undo point made stale by a wake turn undoes the last turn instead of refusing', async () => {
  let rows = undoRows('u1', 'a1', 'u2', 'a2');
  undoState(rows);
  const bodies = [];
  const hints = [];
  const undo = createUndo(deps({
    net: stub({ requireLive: () => true, api: async (_url, opts) => { bodies.push(JSON.parse(opts.body)); return {}; } }),
    sync: stub({ flushPending: async () => {} }),
    traces: stub({ runIsActive: () => false, serialMessages: () => rows }),
    picker: stub({ setHint: (text, kind) => hints.push([text, kind]) }),
  }));
  undo.rememberUndo(undoRows('u1', 'a1'));
  rows = undoRows('u1', 'a1', 'u2', 'a2', 'wu', 'wa');
  await undo.undoConversation();
  assert.deepEqual(bodies.map((b) => b.messages.map((m) => m.id)), [['u1', 'a1', 'u2', 'a2']]);
  assert.equal(S.undoStack.length, 0);
  assert.equal(hints.some(([, kind]) => kind === 'warn'), false);
});

test('an undo that meets a revision it had not heard of retries once against the latest state', async () => {
  const rows = undoRows('u1', 'a1');
  undoState(rows);
  S.input.value = 'still typing';
  const revisions = [];
  let reconciled = 0;
  const undo = createUndo(deps({
    net: stub({ requireLive: () => true, api: async (_url, opts) => {
      revisions.push(JSON.parse(opts.body).expected_revision);
      if (revisions.length === 1) throw Object.assign(new Error('revision conflict'), { status: 409 });
      return {};
    } }),
    sync: stub({ flushPending: async () => {}, reconcileThread: async () => { reconciled += 1; S.serverRevision = 8; } }),
    traces: stub({ runIsActive: () => false, serialMessages: () => rows }),
  }));
  await undo.undoConversation();
  assert.deepEqual(revisions, [7, 8]);
  assert.equal(reconciled, 1);
  assert.equal(S.redoStack.length, 1);
});
