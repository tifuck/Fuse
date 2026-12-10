// The assistant's entry points on /chat (static/chat/assistant-core.js): what
// the pinned row and the header avatar say, the shortcut and the way back.
const { test } = require('node:test');
const assert = require('node:assert/strict');

const core = () => import('../../static/chat/assistant-core.js');

const noon = new Date(2026, 10, 29, 12, 0);
const ask = { kind: 'ask', public_id: 'Ask12345', ref: 'a1', actions: ['allow', 'deny', 'open'] };
const failed = { kind: 'failed', public_id: 'Fail1234', ref: 'r1', actions: ['open'] };
const unread = { kind: 'unread', public_id: 'Done1234', ref: null, actions: ['open'] };
const run = { kind: 'run', public_id: 'Run12345', ref: 'r2', actions: ['stop', 'open'] };
const command = { kind: 'command', public_id: null, ref: 'j1', actions: [] };
const question = { kind: 'question', public_id: 'Ques1234', ref: null, actions: [] };

test('entry view: what needs the user, what runs, else what is ready, else all clear', async () => {
  const { entryView } = await core();
  const profile = { name: 'Quill', settings: { quiet: null } };
  assert.deepEqual(entryView(profile, { needs: [ask, failed, unread], moving: [run, run, run, command] }, noon),
    { name: 'Quill', status: '1 needs you, 1 failed, 3 running', state: 'needs', needs: true, badge: { n: 1, tone: 'wait', word: 'waiting' } });
  assert.deepEqual(entryView(profile, { needs: [ask], moving: [] }, noon).status, '1 needs you');
  assert.deepEqual(entryView(profile, { needs: [unread], moving: [run] }, noon),
    { name: 'Quill', status: '1 running', state: 'working', needs: false, badge: { n: 1, tone: 'run', word: 'running' } });
  assert.equal(entryView(profile, { needs: [unread, unread], moving: [] }, noon).status, '2 ready');
  assert.equal(entryView(profile, { needs: [unread, unread], moving: [] }, noon).badge, null);
  assert.deepEqual(entryView(profile, { needs: [], moving: [command] }, noon),
    { name: 'Quill', status: 'All clear', state: 'idle', needs: false, badge: null });
  assert.equal(entryView({ name: 'Quill', settings: { quiet: { from: '11:00', to: '13:00' } } }, { needs: [], moving: [] }, noon).state, 'sleeping');
  assert.equal(entryView(null, null, noon).name, 'Assistant');
});

test('an open question is counted, never as something that needs the user', async () => {
  const { entryView } = await core();
  const profile = { name: 'Quill', settings: { quiet: null } };
  assert.deepEqual(entryView(profile, { needs: [question], moving: [run] }, noon),
    { name: 'Quill', status: '1 question, 1 running', state: 'working', needs: false, badge: { n: 1, tone: 'ask', word: 'questions' } });
  assert.deepEqual(entryView(profile, { needs: [question, ask], moving: [] }, noon).badge, { n: 1, tone: 'wait', word: 'waiting' });
});

test('a failure is red, not something waiting on the user', async () => {
  const { entryView } = await core();
  const profile = { name: 'Quill', settings: { quiet: null } };
  assert.deepEqual(entryView(profile, { needs: [failed, question], moving: [] }, noon),
    { name: 'Quill', status: '1 failed, 1 question', state: 'error', needs: false, badge: { n: 1, tone: 'fail', word: 'failed' } });
});

test('Ctrl or Cmd + J, nothing else', async () => {
  const { isAssistantKey } = await core();
  assert.equal(isAssistantKey({ ctrlKey: true, key: 'j' }), true);
  assert.equal(isAssistantKey({ metaKey: true, key: 'J' }), true);
  assert.equal(isAssistantKey({ ctrlKey: true, shiftKey: true, key: 'J' }), false);
  assert.equal(isAssistantKey({ ctrlKey: true, altKey: true, key: 'j' }), false);
  assert.equal(isAssistantKey({ key: 'j' }), false);
});

test('the way back is only ever a chat page of this site', async () => {
  const { backTarget } = await core();
  assert.equal(backTarget('/chat?t=Abc12345'), '/chat?t=Abc12345');
  assert.equal(backTarget('/chat'), '/chat');
  for (const bad of [null, '', '//evil.example/chat', 'https://evil.example/chat', '/chatroom', '/settings', '/chat\\..\\x']) {
    assert.equal(backTarget(bad), '', String(bad));
  }
});
