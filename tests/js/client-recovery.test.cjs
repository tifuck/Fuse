// Browser state transitions with recording transports and no real DOM.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const vm = require('node:vm');
const { S } = require('../../static/chat/state.js');
const { createPanels } = require('../../static/chat/panels.js');
const { endShell } = require('../../static/chat/terminal.js');
const { createSend } = require('../../static/chat/turns/send.js');
const { createDrafts } = require('../../static/chat/composer/drafts.js');
const { createNet } = require('../../static/chat/net.js');
const { createStream } = require('../../static/chat/sync/stream.js');

const noop = () => {};
const stub = (methods = {}) => new Proxy(methods, { get: (obj, key) => obj[key] ?? noop });
const timers = [];
global.window = { setTimeout: (fn) => timers.push(fn), clearTimeout: noop, addEventListener: noop };
global.document = { querySelector: () => null, addEventListener: noop,
  createElement: () => ({ content: { firstElementChild: { remove: noop } } }) };
global.requestAnimationFrame = (fn) => fn();

test('boot leaves a queued snapshot to the read that names its commands', () => {
  const script = readFileSync(require.resolve('../../static/chat-boot.js'), 'utf8');
  function requests(keys) {
    const seen = [];
    vm.runInNewContext(script, {
      location: { pathname: '/chat', search: '?t=target' }, window: {}, URLSearchParams, AbortController,
      localStorage: { length: keys.length, key: i => keys[i], getItem: k => keys.includes(k) ? '[]' : null },
      fetch: async path => { seen.push(path); },
    });
    return seen;
  }
  assert.deepEqual(requests(['fuse.chat.queue.target.item.one']), ['/chat/sync']);
  assert.deepEqual(requests(['fuse.chat.queue.target']), ['/chat/sync']);
  const regular = requests(['fuse.chat.queue.target.item.deleted.one', 'fuse.chat.queue.other.item.two']);
  assert.equal(regular.length, 2);
  assert.match(regular[1], /^\/chat\/threads\/target\?/);
});

test('a moved project locks the old file immediately and keeps edits with their original binding and version', async () => {
  let project = { host_id: 1, project_id: 2, remote_path: '/one' };
  const reads = [], puts = [];
  const api = async (url, opts) => {
    if (!opts) return new Promise((resolve) => reads.push(resolve));
    puts.push(JSON.parse(opts.body));
    throw Object.assign(new Error('File changed'), { status: 409 });
  };
  Object.assign(S, { currentId: 't', root: { classList: stub() }, memoryOpen: true, agentsTab: {}, agentsBody: {},
    agentsSave: {}, agentsStatus: { classList: stub() } });
  const panels = createPanels({ sidebar: { sessionProject: () => project, threadById: () => ({ kind: 'project' }) },
    net: { api, requireLive: () => true }, picker: stub() });
  const file = { applicable: true, state: 'loaded', binding: 'one', version: 'original', body: 'old' };
  panels.renderProjectAgents(file);
  S.agentsBody.value = 'edit';
  panels.editProjectAgents();
  const old = panels.refreshProjectAgents();
  project = { ...project, remote_path: '/two' };
  const refreshing = panels.syncProjectAgents();
  assert.equal(S.agentsSave.disabled, true);
  await panels.saveProjectAgents();
  assert.equal(puts.length, 0);
  reads[1]({ ...file, binding: 'two', body: 'other' });
  await refreshing;
  reads[0](file);
  await old;
  assert.equal(S.agentsBody.value, 'other');
  project = { ...project, remote_path: '/one' };
  S.currentId = 'another chat in the original project';
  panels.renderProjectAgents({ ...file, version: 'changed' });
  assert.equal(S.agentsBody.value, 'edit');
  await panels.saveProjectAgents();
  assert.deepEqual(puts, [{ content: 'edit', binding: 'one', version: 'original' }]);
  assert.equal(panels.hasAgentsDrafts(), true);
});

test('the result of saving instructions cannot replace a different project opened mid-save', async () => {
  let finish;
  const api = () => new Promise((resolve) => { finish = resolve; });
  let project = { host_id: 1, project_id: 2, remote_path: '/one' };
  Object.assign(S, { currentId: 't', root: { classList: stub() }, memoryOpen: true, agentsTab: {}, agentsBody: {},
    agentsSave: {}, agentsStatus: { classList: stub() } });
  const panels = createPanels({ sidebar: { sessionProject: () => project }, net: { api, requireLive: () => true }, picker: stub() });
  const file = { applicable: true, state: 'loaded', binding: 'one', version: 'original', body: 'old' };
  panels.renderProjectAgents(file);
  S.agentsBody.value = 'save me';
  panels.editProjectAgents();
  const saving = panels.saveProjectAgents();
  S.agentsBody.value = 'typed while saving';
  panels.editProjectAgents();
  project = { ...project, host_id: 3, project_id: 4 };
  panels.renderProjectAgents({ ...file, binding: 'two', body: 'other' });
  finish({ ...file, version: 'updated', body: 'save me' });
  await saving;
  assert.equal(S.agentsBody.value, 'other');
  assert.equal(S.agentsSave.disabled, false);
  assert.equal(panels.hasAgentsDrafts(), true);
});

test('closing a terminal lost to another tab sends neither close nor DELETE', () => {
  const sent = [];
  const session = { id: 'shell', state: 'lost', kill: () => sent.push('close') };
  const net = { api: async (_, opts) => sent.push(opts.method) };
  endShell(session, net);
  assert.deepEqual(sent, []);
  session.state = 'live';
  endShell(session, net);
  assert.deepEqual(sent, ['close', 'DELETE']);
});

function sender(api, extra) {
  Object.assign(S, { currentId: 't', modelId: 'm', messages: [], generation: 1, log: { after: noop }, navigation: 0,
    pendingTurn: null, pendingProject: null, pendingAttachments: [], drafts: new Map(), draftFiles: new Map(),
    input: { value: 'prompt' }, ...extra });
  return createSend({ composer: stub(), picker: stub(), transcript: stub(), ui: stub(), panels: stub(), traces: stub(),
    net: stub({ requireLive: () => true, api, unpackThread: (thread) => thread }), sidebar: stub({ bindCreatePayload: (p) => p }),
    sync: stub({ setPendingTurn: (entry) => { S.pendingTurn = entry; }, reconcileThread: async () => {} }) });
}

const attachment = { id: 'a', name: 'a.txt', kind: 'text', data: 'original' };

test('matching text does not retry an unconfirmed send with different attachments', async () => {
  const calls = [];
  const pendingTurn = { id: 't', body: { text: 'prompt', command_id: 'cmd', attachments: [attachment] } };
  const send = sender(async (_, opts) => { calls.push(JSON.parse(opts.body)); return { thread: {} }; }, { pendingTurn });
  for (const files of [[], [{ ...attachment, data: 'changed' }], [{ ...attachment, id: 'b' }], [attachment, attachment]]) {
    S.pendingAttachments = files;
    assert.equal(await send.completeTurn('prompt', null), false);
    assert.equal(S.pendingTurn, pendingTurn);
    assert.deepEqual(S.pendingAttachments, files);
  }
  assert.equal(calls.length, 0);
  S.pendingAttachments = [{ ...attachment }];
  assert.equal(await send.completeTurn('prompt', null), true);
  assert.deepEqual(calls, [pendingTurn.body]);
});

test('refusing a first turn after creation leaves the draft and files on the new thread', async () => {
  const send = sender(async (url) => {
    if (url === '/chat/threads') return { id: 'new', revision: 1 };
    throw Object.assign(new Error('Refused'), { status: 422 });
  }, { currentId: null, pendingProject: { host_id: 1, project_id: 2 }, pendingAttachments: [attachment] });
  assert.equal(await send.completeTurn('prompt', null), false);
  assert.equal(S.pendingTurn, null);
  assert.deepEqual([...S.drafts], [['new', 'prompt']]);
  assert.deepEqual([...S.draftFiles], [['new', [attachment]]]);
});

test('a newer remote draft after the local echo wins even before the PUT returns', async () => {
  let fail;
  const net = { api: () => new Promise((_, reject) => { fail = reject; }) };
  class Drafts extends Map { remote(key, value) { this.set(key, value); } }
  Object.assign(S, { drafts: new Drafts([['t', 'local']]), currentId: 't', input: { value: 'local' }, stash: new Map() });
  const drafts = createDrafts({ net, input: stub(), sidebar: stub() });
  S.drafts.save('t', 'local');
  timers.shift()();
  drafts.applyRemoteDraft('t', 'older', 'other');
  assert.equal(S.input.value, 'local');
  drafts.applyRemoteDraft('t', 'local', S.draftOrigin);
  drafts.applyRemoteDraft('t', 'newer', 'other');
  fail(new Error('Lost reply'));
  await new Promise((resolve) => setImmediate(resolve));
  assert.equal(S.input.value, 'newer');
  assert.equal(timers.length, 0, 'the acknowledged write must not retry over the newer one');
});

test('a truncated success is not an acknowledgement; a bodyless 204 is', async () => {
  global.fetch = async () => new Response('{"cursor":');
  const net = createNet({});
  await assert.rejects(net.api('/chat/sync'), net.isTransportError);
  global.fetch = async () => new Response(null, { status: 204 });
  assert.deepEqual(await net.api('/chat/drafts'), {});
});

test('a malformed initial sync keeps the last cursor and retries the snapshot', async () => {
  const asked = [];
  Object.assign(S, { syncInitialized: false, syncEpoch: 0, cursor: 4, reconnectAttempt: 0, socket: null });
  const stream = createStream({ net: { api: async (url) => { asked.push(url); return { cursor: 10 }; } }, status: stub() });
  await stream.connectSync(true);
  assert.equal(S.cursor, 4);
  assert.equal(S.syncInitialized, false);
  await timers.shift()();
  assert.deepEqual(asked, ['/chat/sync', '/chat/sync']);
});

test('cancelling sign-out keeps local work and allows a later sign-out', async () => {
  const events = {}, removed = [];
  let confirmed = false, submits = 0;
  const storage = { removeItem: (key) => removed.push(key), length: 0 };
  class Form { getAttribute() { return '/logout'; } submit() { submits++; } }
  const listen = (name, fn) => { events[name] = fn; };
  const world = { document: { addEventListener: listen }, window: { addEventListener: listen, fuseUnsaved: () => true,
    fuseConfirm: async () => confirmed }, HTMLFormElement: Form, navigator: {}, sessionStorage: storage, localStorage: storage };
  vm.runInNewContext(readFileSync(require.resolve('../../static/notifications.js'), 'utf8'), world);
  const submit = () => events.submit({ target: new Form(), preventDefault: noop });
  await submit();
  assert.equal(submits, 0);
  assert.equal(events.pagehide, undefined);
  confirmed = true;
  await submit();
  assert.equal(submits, 1);
  assert.deepEqual(removed, []);
  events.pagehide();
  assert.ok(removed.includes('fuse.chat.pendingTurn'));
  assert.ok(removed.includes('fuse.chat.newDraft.v1'));
});
