// The live transcript, in-memory undo points and storage have separate lifetimes.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { S } = require('../../static/chat/state.js');
const { createUndo } = require('../../static/chat/sidebar/undo.js');
const { createMerge } = require('../../static/chat/traces/merge.js');
const { createPersist } = require('../../static/chat/sync/persist.js');

function history(messages) {
  const store = new Map();
  global.sessionStorage = { getItem: k => store.get(k), setItem: (k, v) => store.set(k, v), removeItem: k => store.delete(k) };
  Object.assign(S, { messages, currentId: null, undoStack: [], redoStack: [], historyRevision: 3, serverRevision: 3,
    pendingTurns: new Map(), STORE_PENDING_TURN: 'pending', STORE_UNDO: 'undo.' });
  const traces = createMerge({ ui: { toolImage: () => null } });
  const undo = createUndo({ traces, composer: { closeSlash() {} }, turns: { closeRewind() {} } });
  return { undo, traces, store };
}

test('undo shares unchanged rows but isolates late command output, usage and attachments', () => {
  const { undo, traces } = history([
    { role: 'user', id: 'u', attachments: [{ data: 'old' }] },
    { role: 'assistant', id: 'a', usage: { tokens: { input: 1 } },
      tools: [{ name: 'run_terminal_command', command_id: 'c', status: 'running', output: 'old' }] },
  ]);
  const first = undo.snapshotMessages();
  S.messages.push({ role: 'user', content: 'next' });
  undo.rememberUndo(first);
  const second = undo.snapshotMessages();
  assert.deepEqual(first._fuseKnownIds, second.map(m => m.id));
  assert.equal(second[0], first[0]);
  assert.equal(second[1], first[1]);
  undo.rememberUndo(second);

  S.messages[0].attachments[0].data = 'new';
  S.messages[1].usage.tokens.input++;
  traces.reconcileBgTraces([{ command_id: 'c', state: 'completed', output: 'new', output_chars: 3 }], false);
  const third = undo.snapshotMessages();
  const fields = rows => [rows[0].attachments[0].data, rows[1].usage.tokens.input, rows[1].tools[0].output];
  assert.deepEqual(fields(first), ['old', 1, 'old']);
  assert.deepEqual(fields(third), ['new', 2, 'new']);
  assert.equal(third[2], second[2]);
});

test('pending recovery stores an exact-fit snapshot and keeps only the request above the cap', () => {
  const { undo, store } = history([{ role: 'assistant', id: 'a', content: '"\n' }]);
  const { setPendingTurn } = createPersist({});
  S.messages[0].content += 'x'.repeat(262144 - JSON.stringify(undo.snapshotMessages()).length);
  const first = { id: 'one', body: { text: 'a', command_id: '1' }, undoSnap: undo.snapshotMessages() };
  setPendingTurn(first);
  S.messages[0].content += 'x';
  const second = { id: 'two', body: { text: 'b', command_id: '2' }, undoSnap: undo.snapshotMessages() };
  setPendingTurn(second);
  assert.deepEqual(JSON.parse(store.get('pending')), [first, { id: 'two', body: second.body }]);
  assert.equal(S.pendingTurns.get('two').undoSnap, second.undoSnap);
});

test('history shares one storage budget across undo and redo and rejects a stale revision', t => {
  const { undo, store } = history([{ role: 'assistant', id: 'a', content: '' }]);
  let save;
  t.mock.method(global, 'setTimeout', fn => { save = fn; });
  S.currentId = 'chat';
  S.messages[0].content = 'x'.repeat(1000000 - JSON.stringify(undo.snapshotMessages()).length);
  S.undoStack.push(undo.snapshotMessages());
  S.redoStack.push([]);
  undo.saveHistoryStacks();
  save();
  assert.equal(S.redoStack.length, 1);
  undo.loadHistoryStacks();
  assert.deepEqual([S.undoStack.length, S.redoStack.length], [1, 0]);
  S.serverRevision++;
  undo.loadHistoryStacks();
  assert.equal(S.undoStack.length, 0);
  assert.equal(store.has('undo.chat'), false);
});
