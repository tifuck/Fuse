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

const classList = (set = new Set()) => ({ add: (name) => set.add(name), remove: (name) => set.delete(name), contains: (name) => set.has(name) });

function baseState(overrides = {}) {
  localStorage.clear();
  Object.assign(S, {
    currentId: 't', generation: 1, sending: false, loading: false, streaming: false, activeRun: null, stoppingRunId: '',
    pendingTurns: new Map(), queuedTurns: [], acceptedQueueCommands: new Set(), sendNowRuns: new Set(), locallyStoppedRuns: new Set(),
    queueEl: null, queueListEl: null, agentsRows: [], modelId: 'offline', root: { classList: classList() }, pendingSend: null,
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

test('per-chat memory opt-out fails closed on create retry and failed PATCH', async () => {
  const { createPanels } = require('../../static/chat/panels.js');
  const { createThreads } = require('../../static/chat/sidebar/threads.js');
  const { createPersist } = require('../../static/chat/sync/persist.js');
  global.document = { createElement: () => ({ className: '', setAttribute: noop, append: noop, remove: noop, textContent: '', content: { firstElementChild: { remove: noop } } }) };
  global.requestAnimationFrame = (fn) => { fn(); return 0; };
  try {
    // 1. Existing chat: failed opt-out PATCH blocks the subsequent send.
    baseState({
      currentId: 'existing', messages: [], pendingCreate: null, pendingTurns: new Map(), pendingAttachments: [],
      saveChain: Promise.resolve(), memoryAvailable: true, memoryMode: 'confirm', memoryEnabled: true,
      threadMemoryOff: false, memoryToggleTask: null, memoryToggleError: null, serverRevision: 1,
      drafts: new Map(), draftFiles: new Map(), input: { value: 'hello', readOnly: false },
      log: { after: noop }, navigation: 0, dirty: false,
    });
    S.root.classList.toggle = noop;
    const calls1 = [];
    const net1 = stub({
      requireLive: () => true,
      api: async (url, opts) => {
        calls1.push([opts.method, url]);
        if (opts.method === 'PATCH') throw Object.assign(new Error('offline'), { status: 503 });
        return { thread: { id: 'existing', revision: 2, event_cursor: 1, messages: [] } };
      },
    });
    const sync1 = stub({ ...createPersist({}), reconcileThread: async () => {} });
    const panels1 = createPanels(deps({ net: net1, sync: sync1, sidebar: stub() }));
    const send1 = createSend(deps({ net: net1, sync: sync1, sidebar: stub({ snapshotMessages: () => [] }), panels: stub({ enabledTools: () => [] }), queue: stub() }));
    await panels1.setThreadMemory(false);
    const ok1 = await send1.completeTurn('hello', null);
    assert.equal(ok1, false);
    assert.deepEqual(calls1, [['PATCH', '/chat/threads/existing']]);

    // 2. Unsent chat: unconfirmed create followed by opt-out patches memory_off before sending turn.
    baseState({
      currentId: null, messages: [], pendingCreate: null, pendingTurns: new Map(), pendingAttachments: [],
      saveChain: Promise.resolve(), memoryAvailable: true, memoryMode: 'confirm', memoryEnabled: true,
      threadMemoryOff: false, memoryToggleTask: null, memoryToggleError: null, serverRevision: 0,
      drafts: new Map(), draftFiles: new Map(), input: { value: 'hello', readOnly: false },
      log: { after: noop }, navigation: 0, dirty: false,
    });
    S.root.classList.toggle = noop;
    const calls2 = [];
    let attempt = 0;
    const net2 = stub({
      requireLive: () => true,
      unpackThread: (t) => t,
      api: async (url, opts) => {
        const body = JSON.parse(opts.body);
        calls2.push([opts.method, url, body.memory_off ?? null]);
        if (url === '/chat/threads' && attempt++ === 0) throw Object.assign(new Error('503'), { status: 503 });
        if (url === '/chat/threads') return { id: 'new-1', revision: 1, memory_off: false, messages: [] };
        if (opts.method === 'PATCH') return { id: 'new-1', revision: 2, memory_off: true };
        return { thread: { id: 'new-1', revision: 3, event_cursor: 1, messages: [] } };
      },
    });
    const sidebar2 = stub({ bindCreatePayload: createThreads({}).bindCreatePayload, snapshotMessages: () => [] });
    const sync2 = stub({ ...createPersist({}), setPendingTurn: (v) => { S.pendingTurn = v; }, setThreadUrl: noop, reconcileThread: async () => {} });
    const panels2 = createPanels(deps({ net: net2, sync: sync2, sidebar: sidebar2 }));
    const send2 = createSend(deps({ net: net2, sync: sync2, sidebar: sidebar2, panels: stub({ enabledTools: () => [] }), queue: stub() }));
    await send2.completeTurn('hello', null);
    await panels2.setThreadMemory(false);
    await send2.completeTurn('hello', null);
    assert.deepEqual(calls2.map(([m, u, off]) => [m, u.split('?')[0], off]), [
      ['POST', '/chat/threads', null],
      ['POST', '/chat/threads', null],
      ['PATCH', '/chat/threads/new-1', true],
      ['POST', '/chat/threads/new-1/turns', null],
    ]);
  } finally {
    delete global.document;
    delete global.requestAnimationFrame;
  }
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
  await tick();
  assert.deepEqual(posts.map(([text]) => text), ['first']);
  posts[0][1].resolve({});
  await tick();
  assert.deepEqual(posts.map(([text]) => text), ['first', 'second']);
  posts[1][1].resolve({});
  await tick();
});

test('messages queued in the same millisecond keep the order they were typed in', async (t) => {
  t.mock.method(Date, 'now', () => 1_000_000);
  baseState();
  const { queue } = makeTurns(async () => { throw new Error('offline'); });
  const typed = ['a', 'b', 'c', 'd', 'e', 'f', 'g', 'h'];
  for (const text of typed) assert.equal(queue.enqueueTurn(text, []), true);
  await tick();
  queue.loadQueue();
  assert.deepEqual(S.queuedTurns.map((item) => item.text), typed);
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

// The server's queue as every device reads it: GET lists, POST adds, DELETE removes.
function sharedQueue(rows = []) {
  const server = { rows, posts: [], reads: 0 };
  server.api = async (url, opts) => {
    if (opts?.method === 'POST') {
      const body = JSON.parse(opts.body);
      server.posts.push(body.text);
      server.rows = [...server.rows.filter((row) => row.id !== body.id), { id: body.id, text: body.text, attachments: [], priority: 0, created: body.created, held: false }];
      return { ok: true, sent: false, held: false };
    }
    if (opts?.method === 'DELETE') { server.rows = server.rows.filter((row) => !url.endsWith('/' + row.id)); return {}; }
    server.reads += 1;
    return { items: server.rows };
  };
  return server;
}
const texts = () => S.queuedTurns.map((item) => item.text);

test('a message queued on another device shows here, and removing it here removes it there', async () => {
  baseState({ activeRun: { id: 'r', status: 'running' } });
  const server = sharedQueue([{ id: 'phone', text: 'from the phone', attachments: [], priority: 0, created: 1, held: false }]);
  const { queue } = makeTurns(server.api);
  assert.equal(queue.enqueueTurn('typed here', []), true);
  await tick();
  await queue.syncQueue();
  assert.deepEqual(texts(), ['from the phone', 'typed here']);
  queue.loadQueue();
  await tick();
  assert.deepEqual(texts(), ['from the phone', 'typed here'], 'a reload from storage keeps it');
  assert.deepEqual(server.posts, ['typed here'], 'the other device\'s copy is never sent back');
  queue.removeQueuedTurn(0);
  await tick();
  assert.deepEqual(server.rows.map((row) => row.text), ['typed here']);
  assert.deepEqual(texts(), ['typed here']);
});

test('a message removed or held on another device follows here; one the server never had stays', async () => {
  baseState({ activeRun: { id: 'r', status: 'running' } });
  let offline = false;
  const server = sharedQueue();
  const { queue } = makeTurns(async (url, opts) => { if (offline && opts?.method === 'POST') throw new Error('offline'); return server.api(url, opts); });
  assert.equal(queue.enqueueTurn('first', []), true);
  assert.equal(queue.enqueueTurn('second', []), true);
  await tick();
  offline = true;
  assert.equal(queue.enqueueTurn('unsent', []), true);
  await tick();
  server.rows = [{ ...server.rows[1], held: true }];
  await queue.syncQueue();
  assert.deepEqual(texts(), ['second', 'unsent']);
  assert.equal(queue.queueHeld(), true);
  server.rows = [{ ...server.rows[0], held: false }];
  await queue.syncQueue();
  assert.equal(queue.queueHeld(), false, 'resumed there, resumed here');
});

test('a queue read overtaken by a change made here is read again', async () => {
  baseState({ activeRun: { id: 'r', status: 'running' } });
  const server = sharedQueue([{ id: 'phone', text: 'from the phone', attachments: [], priority: 0, created: 1, held: false }]);
  const slow = deferred();
  const { queue } = makeTurns(async (url, opts) => {
    if (opts?.method || server.reads) return server.api(url, opts);
    server.reads += 1;
    const items = server.rows;
    await slow.promise;
    return { items };
  });
  const read = queue.syncQueue();
  assert.equal(queue.enqueueTurn('typed here', []), true);
  await tick();
  slow.resolve();
  await read;
  await tick();
  assert.deepEqual(texts(), ['from the phone', 'typed here']);
});

test('at rest only the server starts another device\'s message', async () => {
  baseState();
  const sent = [];
  const server = sharedQueue([{ id: 'phone', text: 'from the phone', attachments: [], priority: 0, created: 1, held: false }]);
  const { queue } = makeTurns(server.api, async (text) => { sent.push(text); return true; });
  await queue.syncQueue();
  await queue.drainQueue();
  assert.deepEqual([texts(), sent], [['from the phone'], []]);
  await queue.sendQueuedNow(S.queuedTurns[0]);
  await tick();
  assert.deepEqual(sent, ['from the phone'], 'Send now still sends it from here');
});

test('a subagent\'s queue replaces the chat\'s while it is open, and Edit withdraws the message first', async () => {
  const calls = [];
  baseState({ agentsOpen: true, agentViewId: 'child', agentRun: { id: 'child', queue: [{ id: 'f1', text: 'also the lexer' }, { id: 'f2', text: 'gone', taken: true }] },
    queuedTurns: [{ id: 'main', text: 'for the main agent' }], input: { value: '', focus: noop }, pendingAttachments: [], drafts: new Map() });
  try {
    const { queue } = makeTurns(async (url, opts) => { calls.push([opts.method, url]); return {}; });
    assert.deepEqual(queue.shownQueue().map((item) => item.id), ['f1', 'f2']);
    await queue.editQueuedTurn(1);
    assert.deepEqual(calls, [], 'the subagent is already reading it');
    await queue.editQueuedTurn(0);
    assert.deepEqual(calls, [['DELETE', '/chat/runs/child/message/f1']]);
    assert.equal(S.input.value, 'also the lexer');
    assert.deepEqual([queue.shownQueue().map((item) => item.id), S.queuedTurns.length], [['f2'], 1]);
  } finally { Object.assign(S, { agentsOpen: false, agentViewId: '', agentRun: null }); }
});

test('a message too large for this browser\'s storage waits on the server, or returns to the box', async () => {
  const image = { id: 'a', kind: 'image', name: 'shot.png', data: 'x'.repeat(100) };
  const real = localStorage.setItem;
  baseState({ activeRun: { id: 'r', status: 'running' }, input: { value: '', focus: noop }, pendingAttachments: [], drafts: new Map(), draftFiles: new Map() });
  localStorage.setItem = (key, value) => { if (String(value).length > 100) throw new Error('QuotaExceededError'); real(key, value); };
  try {
    const server = sharedQueue();
    const { queue } = makeTurns(server.api);
    assert.equal(queue.enqueueTurn('look', [image]), true);
    await tick();
    assert.deepEqual([server.posts, texts()], [['look'], ['look']]);
    queue.loadQueue();
    assert.deepEqual(texts(), ['look'], 'kept without this browser\'s storage');

    const refused = makeTurns(async (url, opts) => { if (opts?.method === 'POST') throw Object.assign(new Error('queue is full'), { status: 413 }); return {}; }).queue;
    S.queuedTurns = [];
    refused.enqueueTurn('again', [image]);
    await tick();
    assert.deepEqual([S.queuedTurns.length, S.input.value, S.pendingAttachments], [0, 'again', [image]]);
  } finally { localStorage.setItem = real; }
});

test('a send is pending, with its text out of the composer, only until the server answers', async () => {
  global.document = { createElement: () => ({ content: { firstElementChild: { remove: noop } } }) };
  global.requestAnimationFrame = (fn) => { fn(); return 0; };
  try {
    baseState({ messages: [], serverRevision: 1, pendingAttachments: [], drafts: new Map(), draftFiles: new Map(), input: { value: 'hello', readOnly: false }, log: { after: noop }, navigation: 0 });
    const state = () => [Boolean(S.pendingSend), S.root.classList.contains('is-composer-sent')];
    let inFlight;
    const drawn = [];
    const send = createSend(deps({
      net: stub({ requireLive: () => true, api: async () => { inFlight = state(); throw Object.assign(new Error('Down'), { status: 503 }); } }),
      panels: stub({ enabledTools: () => [] }),
      sidebar: stub({ snapshotMessages: () => [] }),
      sync: stub({ flushPending: async () => {}, setPendingTurn: (v) => { S.pendingTurn = v; } }),
      ui: stub({ syncLiveDock: () => drawn.push(state()) }),
      queue: stub(),
    }));
    assert.equal(await send.completeTurn('hello', null), false);
    assert.deepEqual(inFlight, [true, true]);
    assert.deepEqual(drawn, [[true, true], [false, false]], 'the status line is drawn at both ends');
    assert.equal(S.input.value, 'hello', 'a failed send keeps its text');
  } finally {
    delete global.document;
    delete global.requestAnimationFrame;
  }
});
