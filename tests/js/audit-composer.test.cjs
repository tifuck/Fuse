// Composer intent and recovery with delayed requests; no DOM or real timers.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { S, draftKey } = require('../../static/chat/state.js');
const { createQueue } = require('../../static/chat/turns/queue.js');
const { createDrafts } = require('../../static/chat/composer/drafts.js');
const { createAttachments } = require('../../static/chat/composer/attachments.js');
const { createProjects } = require('../../static/chat/sidebar/projects.js');
const { createBoot } = require('../../static/chat/boot.js');
const { createPanels } = require('../../static/chat/panels.js');
const { createApply } = require('../../static/chat/sync/apply.js');

const noop = () => {};
const tick = () => new Promise((resolve) => setImmediate(resolve));
const stub = (named = {}) => new Proxy(named, { get: (t, k) => k in t ? t[k] : noop });
const deps = (named = {}) => new Proxy(named, { get: (t, k) => k in t ? t[k] : stub() });
const timers = new Set();
const fire = () => { for (const fn of [...timers]) { timers.delete(fn); fn(); } };
global.window = { addEventListener: noop, clearTimeout: (fn) => timers.delete(fn), setTimeout: (fn) => { timers.add(fn); return fn; } };
class Drafts extends Map {
  remote(key, text) { return text ? this.set(key, text) : this.delete(key); }
}
function reset() {
  timers.clear();
  Object.assign(S, { config: { uid: 1 }, currentId: 't', modelId: 'offline', input: stub({ value: '' }),
    pendingProject: null, projects: [], drafts: new Drafts(), draftFiles: new Map(), stash: new Map(),
    pendingTurn: null, pendingAttachments: [], queuedTurns: [], acceptedQueueCommands: new Set(),
    queueEl: null, attachList: null, ATTACH_MAX: 4 });
}

test('Edit on a held message does not enqueue or replace the current text or files', () => {
  reset();
  const item = { id: 'a', text: 'edit this' };
  S.queuedTurns = [item];
  const hints = [];
  const queue = createQueue(deps({ picker: stub({ setHint: (text) => hints.push(text) }) }));
  for (const [text, files] of [['unfinished', []], ['', [{ id: 'f' }]]]) {
    S.input.value = text;
    S.pendingAttachments = files;
    queue.editQueuedTurn(0);
    assert.deepEqual(S.queuedTurns, [item]);
    assert.equal(S.input.value, text);
    assert.equal(S.pendingAttachments, files);
  }
  assert.equal(hints.length, 2);
});

test('running after a lost ACK: neither Enter nor a reloaded queue sends past the pending command', async () => {
  reset();
  const posted = [];
  const item = { id: 'q', text: 'later', created: Date.now() };
  const key = 'fuse.chat.queue.t.item.q';
  global.localStorage = { length: 1, key: () => key, getItem: (k) => k === key ? JSON.stringify(item) : null, removeItem: noop, setItem: noop };
  S.streaming = true;
  S.pendingTurn = { id: 't', body: { text: 'original', command_id: 'first' } };
  S.input.value = 'original';
  const queue = createQueue(deps({ net: stub({ api: async (_, opts) => { posted.push(JSON.parse(opts.body)); return {}; } }) }));
  queue.queueIncomingTurn();
  assert.equal(S.input.value, 'original');
  assert.deepEqual(S.queuedTurns, []);
  queue.loadQueue();
  assert.equal(S.queuedTurns[0].id, 'q');
  await queue.sendQueuedNow(S.queuedTurns[0]);
  await queue.mirrorsSettled();
  assert.deepEqual(posted, []);
  assert.equal(S.pendingTurn.body.command_id, 'first');
  await tick();
  S.pendingTurn = null;
  queue.loadQueue();
  await queue.mirrorsSettled();
  assert.deepEqual(posted.map((p) => p.id), ['q']);
  delete global.localStorage;
});

test('Plan in chat fills an empty composer but leaves a synced draft alone', async () => {
  for (const saved of ['my notes', '']) {
    reset();
    Object.assign(S, { currentId: null, historyMobile: { matches: false }, composerVersion: 0, syncInitialized: false });
    global.window.location = new URL('https://fuse.test/chat?draft=plan');
    global.history = { replaceState: noop };
    const sync = stub({ connectSync: async () => { S.input.value = saved; S.syncInitialized = true; } });
    createBoot(deps({ sync }));
    await tick();
    assert.equal(S.input.value, saved || 'plan');
    delete global.history;
  }
});

test('a draft clear waits for the older save, but a different chat saves independently', async () => {
  reset();
  const sent = [];
  let finish;
  const drafts = createDrafts(deps({ net: { api: async (_, opts) => {
    const { key, text } = JSON.parse(opts.body);
    sent.push([key, text]);
    if (text === 'old') await new Promise((resolve) => { finish = resolve; });
  } } }));
  S.drafts.save('t', 'old');
  fire();
  drafts.applyRemoteDraft('t', 'old', S.draftOrigin);
  S.drafts.save('t', '');
  S.drafts.save('other', 'another');
  fire();
  assert.deepEqual(sent, [['t', 'old'], ['other', 'another']]);
  assert.equal(drafts.hasUnsavedDrafts(), true);
  finish();
  await tick();
  assert.deepEqual(sent[2], ['t', '']);
  assert.equal(drafts.hasUnsavedDrafts(), false);
});

test('a refused draft survives sync and reload, warns, and does not retry until edited', async () => {
  reset();
  const warnings = [];
  const ctx = deps({ net: { api: async () => { throw Object.assign(new Error('too large'), { status: 413 }); } },
    sync: stub({ showFailure: (_, error) => warnings.push(error.status) }) });
  const drafts = createDrafts(ctx);
  S.drafts.set('t', 'local');
  S.drafts.save('t', 'local');
  fire();
  await tick();
  assert.deepEqual(warnings, [413]);
  assert.equal(timers.size, 0);
  assert.equal(drafts.hasUnsavedDrafts(), true);
  const saved = drafts.refusedDrafts();
  reset();
  const restored = createDrafts(deps({ net: { api: async () => ({}) } }));
  restored.restoreRefusedDrafts(saved);
  restored.acceptDrafts({ t: 'server' }, performance.now());
  restored.applyRemoteDraft('t', 'other', 'another tab');
  assert.equal(S.input.value, 'local');
  assert.equal(restored.hasUnsavedDrafts(), true);
  S.drafts.save('t', 'edited');
  fire();
  await tick();
  assert.equal(restored.hasUnsavedDrafts(), false);
});

test('project moves rekey dormant files and unsaved text, including a file still being read', async () => {
  reset();
  Object.assign(S, { currentId: null, pendingProject: { project_id: 2, host_id: 1 }, projects: [{ id: 2, host_id: 1 }],
    threads: [], archivedThreads: [], searchThreads: [], searchArchived: [], searchProjects: [] });
  const sent = [];
  const drafts = createDrafts(deps({ net: { api: async (_, opts) => { sent.push(JSON.parse(opts.body)); } } }));
  const projects = createProjects(deps({ composer: stub(drafts), threads: stub({ sessionProject: () => S.pendingProject }) }));
  const files = [{ id: 'kept' }];
  S.draftFiles.set('p:1:3', files);
  S.drafts.set(draftKey(), 'unsaved');
  S.drafts.save(draftKey(), 'unsaved');
  const attachments = createAttachments(deps({ sync: { showFailure: (_, error) => { throw error; } } }));
  await attachments.addFiles([{ name: 'test.js', type: 'text/javascript', text: async () => {
    projects.acceptProjects([{ id: 2, host_id: 4 }, { id: 3, host_id: 5 }]);
    return 'source';
  } }]);
  fire();
  assert.equal(S.input.value, 'unsaved');
  assert.equal(S.drafts.has('p:1:2'), false);
  assert.equal(S.draftFiles.get('p:5:3'), files);
  assert.equal(S.draftFiles.has('p:1:3'), false);
  assert.deepEqual(sent.map((body) => [body.key, body.text]), [['p:4:2', 'unsaved']]);
  assert.deepEqual(S.pendingAttachments.map((a) => [a.mime, a.data]), [['text/plain', 'source']]);
});

test('source extensions get a supported text MIME and structured types are retained', async () => {
  reset();
  const file = (name, type) => ({ name, type, text: async () => 'data' });
  await createAttachments(deps()).addFiles([file('test.ts', 'video/mp2t'), file('a.css', 'text/css'), file('b.json', 'application/json')]);
  assert.deepEqual(S.pendingAttachments.map((a) => a.mime), ['text/plain', 'text/plain', 'application/json']);
});

test('a preference conflict rebases unsaved instructions without overwriting a remote profile', async () => {
  reset();
  Object.assign(S, { root: { classList: { toggle: noop } }, contextRevision: 1, contextBase: { instructions: 'old', profile: 'first' },
    contextEdit: 1, contextSaving: null, contextConflict: false, memoryDirty: true, instructions: 'local', profile: 'first' });
  const writes = [];
  const net = { isLive: () => true, api: async (_, opts) => {
    if (!opts) return { revision: 2, recaps: false, instructions: 'old', profile: 'remote' };
    writes.push(JSON.parse(opts.body));
    if (writes.length === 1) throw Object.assign(new Error('changed'), { status: 409 });
    return { revision: 3, instructions: 'local', profile: 'remote' };
  } };
  const panels = createPanels(deps({ net, sync: stub({ acceptContext: (data) => apply.acceptContext(data) }) }));
  const apply = createApply(deps({ panels }));
  await panels.saveMemory();
  assert.deepEqual(writes.map((b) => [b.expected_revision, b.instructions, b.profile]), [[1, 'local', 'first'], [2, 'local', 'remote']]);
  assert.equal(S.recapsEnabled, false);
  assert.equal(S.memoryDirty, false);
  S.profile = 'in progress';
  panels.queueMemorySave();
  apply.acceptContext({ revision: 4, profile: 'other edit', instructions: 'local' });
  await assert.rejects(panels.saveMemory(), /changed elsewhere/);
  assert.equal(S.profile, 'in progress');
  assert.equal(S.memoryDirty, true);
  assert.equal(writes.length, 2);
});
