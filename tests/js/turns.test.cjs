// Stop and queue drain against the run and chat they were started for:
// a stale Stop, a failed cancel, a chat switch mid-drain (turns/**).
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { S } = require('../../static/chat/state.js');
const { createQueue } = require('../../static/chat/turns/queue.js');
const { createSend } = require('../../static/chat/turns/send.js');
const { runIsActive } = require('../../static/chat/traces/semantics.js');

const noop = () => {};
const stub = (named = {}) => new Proxy(named, { get: (t, k) => (k in t ? t[k] : k === 'then' ? undefined : noop) });
function storage() {
  const map = new Map();
  return { get length() { return map.size; }, key: (i) => [...map.keys()][i] ?? null, getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => map.set(k, String(v)), removeItem: (k) => map.delete(k), clear: () => map.clear() };
}
global.localStorage = storage();
// Timers never fire: nothing here waits on real time.
global.window = { setTimeout: () => 0, clearTimeout: noop };
const deferred = () => { let resolve; const promise = new Promise((r) => { resolve = r; }); return { promise, resolve }; };
const tick = () => new Promise((resolve) => setImmediate(resolve));
const COLLABORATORS = ['composer', 'context', 'net', 'overlays', 'panels', 'picker', 'sidebar', 'sync', 'transcript', 'ui'];
const deps = (named) => Object.assign(Object.fromEntries(COLLABORATORS.map((k) => [k, stub()])), { traces: stub({ runIsActive }) }, named);

function baseState(overrides = {}) {
  localStorage.clear();
  Object.assign(S, {
    currentId: 't', generation: 1, sending: false, loading: false, streaming: false, activeRun: null, stoppingRunId: '',
    pendingTurns: new Map(), queuedTurns: [], acceptedQueueCommands: new Set(), sendNowRuns: new Set(), locallyStoppedRuns: new Set(),
    queueEl: null, queueListEl: null, agentsRows: [], modelId: 'offline',
  }, overrides);
}

function makeTurns(api, completeTurn) {
  const net = stub({ api, requireLive: () => true });
  const sync = stub({ reconcileThread: async () => {} });
  const queue = createQueue(deps({ net, sync, send: { completeTurn: (...args) => (completeTurn || send.completeTurn)(...args), stopActiveRun: (...args) => send.stopActiveRun(...args) } }));
  const send = createSend(deps({ net, sync, queue }));
  return { queue, send };
}

test('Stop main agent chosen after the reply ended does not stop the next run', async () => {
  baseState({ activeRun: { id: 'old', status: 'running' }, agentsRows: [{ background: true, status: 'running' }] });
  const calls = [];
  const { queue, send } = makeTurns(async (url) => { calls.push(url); return {}; });
  assert.equal(queue.enqueueTurn('later', []), true);
  window.fuseChoose = async () => { S.activeRun = { id: 'new', status: 'running' }; return 'main'; };
  await send.requestStop();
  delete window.fuseChoose;
  assert.deepEqual(calls.filter((url) => url.includes('/cancel')), []);
  assert.equal(S.activeRun.cancel_requested, undefined);
  assert.equal(queue.queueHeld(), false, 'the rest of the queue is not held');
});

test('a Stop whose cancel fails releases the hold it placed', async () => {
  baseState({ activeRun: { id: 'r', status: 'running' } });
  const { queue, send } = makeTurns(async (url) => {
    if (url.includes('/cancel')) throw Object.assign(new Error('Server error'), { status: 503 });
    return {};
  });
  assert.equal(queue.enqueueTurn('later', []), true);
  await send.stopActiveRun('', 'r');
  assert.equal(queue.queueHeld(), false);
  assert.equal(localStorage.getItem('fuse.chat.queue.cancel.r'), null);
  assert.equal(S.locallyStoppedRuns.has('r'), false);
  assert.equal(S.activeRun.cancel_requested, false);
});

test('a queue drain waiting on a Cancel does not send into the chat opened meanwhile', async () => {
  baseState({ currentId: 'a' });
  const deletes = [];
  const sent = [];
  const { queue } = makeTurns(async (url, opts) => {
    if (opts?.method !== 'DELETE') return {};
    const reply = deferred();
    deletes.push(reply);
    return reply.promise;
  }, async (text) => { sent.push(text); return true; });
  assert.equal(queue.enqueueTurn('cancel me', []), true);
  assert.equal(queue.enqueueTurn('keep me', []), true);
  const keep = S.queuedTurns[1];
  queue.removeQueuedTurn(0);
  const draining = queue.drainQueue();
  await tick();
  S.currentId = null; S.generation += 1;
  deletes.forEach((reply) => reply.resolve({}));
  await draining;
  assert.deepEqual(sent, []);
  assert.equal(queue.queueItemSending(keep), false);
});

test('a queued turn for a chat no longer open is refused before anything is sent', async () => {
  baseState({ currentId: 'b' });
  const calls = [];
  const { send } = makeTurns(async (url) => { calls.push(url); return {}; });
  assert.equal(await send.completeTurn('for a', [], { queueId: 'q1', origin: 'a', queueBody: { id: 'q1', text: 'for a' } }), false);
  assert.deepEqual(calls, []);
  assert.equal(S.sending, false);
});

test('a Cancel goes out after the copy of its message still being written', async () => {
  baseState();
  const calls = [];
  const posts = [];
  const { queue } = makeTurns(async (url, opts) => {
    calls.push(opts?.method);
    if (opts?.method !== 'POST') return {};
    const reply = deferred();
    posts.push(reply);
    return reply.promise;
  });
  assert.equal(queue.enqueueTurn('cancel me', []), true);
  await tick();
  queue.removeQueuedTurn(0);
  await tick();
  assert.deepEqual(calls, ['POST'], 'the server would queue it again after the Cancel');
  posts[0].resolve({});
  await tick();
  assert.deepEqual(calls, ['POST', 'DELETE']);
});

test('a reopened chat hands its unsent queue to the server one item at a time, in order', async () => {
  baseState();
  let offline = true;
  const posts = [];
  const { queue } = makeTurns(async (url, opts) => {
    if (offline) throw new Error('offline');
    const reply = deferred();
    posts.push([JSON.parse(opts.body).text, reply]);
    return reply.promise;
  });
  assert.equal(queue.enqueueTurn('first', []), true);
  assert.equal(queue.enqueueTurn('second', []), true);
  await tick();
  offline = false;
  queue.loadQueue();
  const order = S.queuedTurns.map((item) => item.text);
  await tick();
  assert.deepEqual(posts.map(([text]) => text), order.slice(0, 1));
  posts[0][1].resolve({});
  await tick();
  assert.deepEqual(posts.map(([text]) => text), order);
  posts[1][1].resolve({});
  await tick();
});

test('the queue waits while a send in this chat is unconfirmed', async () => {
  baseState({ pendingTurn: { id: 't', body: { text: 'earlier' } } });
  const sent = [];
  const { queue } = makeTurns(async () => ({}), async (text) => { sent.push(text); return true; });
  assert.equal(queue.enqueueTurn('later', []), true);
  await tick();
  await queue.drainQueue();
  assert.deepEqual(sent, [], 'its retry is the next turn');
  S.pendingTurn = null;
  await queue.drainQueue();
  assert.deepEqual(sent, ['later']);
});

test('failed Stop releases its stop hint, and mirror hold records under the item origin thread', async () => {
  baseState({ currentId: 'a', activeRun: { id: 'r1', status: 'running' } });
  const released = [];
  const net = stub({
    api: async (url) => {
      if (url.includes('/cancel')) throw Object.assign(new Error('Fail'), { status: 500 });
      return {};
    },
    requireLive: () => true,
  });
  const sync = stub({ reconcileThread: async () => {} });
  const picker = stub({ releaseHint: (k) => released.push(k) });
  const queue = createQueue(deps({ net, sync, picker, send: stub() }));
  const send = createSend(deps({ net, sync, picker, queue }));
  await send.stopActiveRun('', 'r1');
  assert.equal(released.includes('stop:r1'), true);

  baseState({ currentId: 'a' });
  const reply = deferred();
  let rendered = 0;
  const net2 = stub({ api: () => reply.promise, requireLive: () => true });
  const queue2 = createQueue(deps({
    net: net2,
    sync,
    send: stub(),
    transcript: stub({ captureThreadViewport: () => ({}), restoreThreadViewport: () => { rendered += 1; } }),
  }));
  assert.equal(queue2.enqueueTurn('queued in a', []), true);
  const itemId = S.queuedTurns[0].id;
  S.currentId = 'b';
  rendered = 0;
  reply.resolve({ held: true });
  await tick();
  assert.equal(queue2.queueHeld('a'), true);
  assert.equal(queue2.queueHeld('b'), false);
  assert.equal(localStorage.getItem('fuse.chat.queue.held.a.' + itemId), '1');
  assert.equal(rendered, 0);
});

test('completeTurn clears pendingCreate on 4xx and clears composer/matching attachments on clearComposer retry', async () => {
  const att1 = { id: 'att-1', name: 'a.txt', mime: 'text/plain', kind: 'text', data: 'abc' };
  const att2 = { id: 'att-2', name: 'b.txt', mime: 'text/plain', kind: 'text', data: 'def' };
  global.document = { createElement: () => ({ className: '', setAttribute: noop, append: noop, remove: noop, textContent: '', content: { firstElementChild: { remove: noop } } }) };
  global.requestAnimationFrame = (fn) => { fn(); return 0; };
  try {
    baseState({
      currentId: null,
      messages: [],
      pendingCreate: null,
      pendingTurns: new Map(),
      pendingAttachments: [],
      drafts: new Map(),
      draftFiles: new Map(),
      input: { value: 'hello', readOnly: false },
      log: { after: noop },
      navigation: 0,
    });
    const send4xx = createSend(deps({
      net: stub({ requireLive: () => true, api: async () => { throw Object.assign(new Error('Invalid'), { status: 422 }); } }),
      panels: stub({ enabledTools: () => [] }),
      sidebar: stub({ bindCreatePayload: (p) => p, snapshotMessages: () => [] }),
      sync: stub({ flushPending: async () => {}, reconcileThread: async () => {} }),
      queue: stub(),
    }));
    await send4xx.completeTurn('hello', null);
    assert.equal(S.pendingCreate, null);

    baseState({
      currentId: 't',
      messages: [],
      serverRevision: 1,
      pendingTurn: { id: 't', body: { text: 'retry me', attachments: [{ ...att1 }], command_id: 'c1' } },
      pendingAttachments: [{ ...att1 }, att2],
      drafts: new Map([['t', 'retry me']]),
      draftFiles: new Map([['t', [{ ...att1 }, att2]]]),
      input: { value: 'retry me', readOnly: false },
      log: { after: noop },
      navigation: 0,
    });
    const sendRetry = createSend(deps({
      net: stub({ requireLive: () => true, unpackThread: (t) => t, api: async () => ({ thread: { id: 't', revision: 2, event_cursor: 1, messages: [] } }) }),
      panels: stub({ enabledTools: () => [] }),
      sidebar: stub({ snapshotMessages: () => [] }),
      sync: stub({ flushPending: async () => {}, reconcileThread: async () => {}, setPendingTurn: (v) => { S.pendingTurn = v; } }),
      queue: stub(),
    }));
    const ok = await sendRetry.completeTurn('retry me', [{ ...att1 }], { clearComposer: true });
    assert.equal(ok, true);
    assert.equal(S.input.value, '');
    assert.equal(S.drafts.has('t'), false);
    assert.deepEqual(S.pendingAttachments, [att2]);
  } finally {
    delete global.document;
    delete global.requestAnimationFrame;
  }
});
