const { test } = require('node:test');
const assert = require('node:assert/strict');
const { S } = require('../../static/chat/state.js');
const { createThreads } = require('../../static/chat/sidebar/threads.js');
const { createUndo } = require('../../static/chat/sidebar/undo.js');

const msg = (id, role = 'assistant') => ({ id, role, content: 'large payload ' + id });
const noop = () => {};
const stub = (overrides = {}) => new Proxy(overrides, { get: (obj, k) => obj[k] || noop });
function setup() {
  Object.assign(S, { currentId: 'a', generation: 1, historyStart: 2, historyMedia: [], messages: [msg('u', 'user'), msg('a')],
    activeRun: null, loading: false, sending: false, streaming: false, serverRevision: 3, viewCursor: 9, saveChain: Promise.resolve(),
    undoStack: [], redoStack: [], input: { value: 'draft' }, drafts: new Map() });
}

test('history pages prepend once, keep live objects, and never restore an older cursor', async () => {
  setup();
  const latest = S.messages.at(-1);
  let reply, reads = 0;
  const threads = createThreads({ transcript: stub(), sync: stub(), net: {
    unpackThread: data => data, api: url => new Promise(resolve => {
      reads++;
      assert.match(url, /revision=3&before=2&anchor=u/);
      reply = () => resolve({ id: 'a', revision: 3, before: 2, history_start: 0, anchor: 'u', event_cursor: 10,
        messages: [msg('old', 'user'), msg('answer')] });
    }),
  } });
  const load = () => threads.loadHistoryUntil(() => false);
  const first = load(), second = load();
  S.viewCursor = 20;
  latest.content = 'live';
  reply();
  await Promise.all([first, second]);
  assert.equal(reads, 1);
  assert.equal(S.viewCursor, 20);
  assert.equal(S.messages.at(-1), latest);
  assert.deepEqual(S.messages.map(m => m.id), ['old', 'answer', 'u', 'a']);
  setup();
  const stale = load();
  S.serverRevision++;
  reply();
  assert.equal(await stale, false);
  assert.deepEqual(S.messages.map(m => m.id), ['u', 'a']);
});

test('undo and redo send only guarded commands; an uncertain retry keeps its command id', async () => {
  setup();
  const sent = [];
  const net = { requireLive: () => true, unpackThread: data => data, isTransportError: e => e.status === 0,
    api: async (url, opts) => {
      sent.push(JSON.parse(opts.body));
      if (sent.length === 1) throw Object.assign(new Error('lost ack'), { status: 0 });
      return sent.length === 2 ? { revision: 4, messages: [msg('old')], inverse: { restore: 'redo-point', end: 'old' } }
        : { revision: 5, messages: [msg('u', 'user'), msg('a')], inverse: { restore: 'undo-point', end: 'a' } };
    } };
  const undo = createUndo({ net, composer: stub(), artifacts: stub(), picker: stub(), turns: stub(), context: stub(), traces: stub(),
    sync: stub({ acceptThread: data => { S.messages = data.messages; S.serverRevision = data.revision; } }) });
  await undo.undoConversation();
  await undo.redoConversation();
  assert.equal(sent.length, 3);
  assert.deepEqual(sent[0], sent[1]);
  assert.ok(sent[0].command_id && sent[0].command_id !== sent[2].command_id);
  assert.deepEqual(sent.map(r => r.expected_revision), [3, 3, 4]);
  assert.deepEqual(sent[0].history, { cut: 'u', end: 'a' });
  assert.deepEqual(sent[2].history, { restore: 'redo-point', end: 'old' });
  assert.ok(sent.every(r => !('messages' in r)));
  assert.equal(S.input.value, 'draft');
  assert.deepEqual(S.undoStack, [{ restore: 'undo-point', end: 'a' }]);
});
