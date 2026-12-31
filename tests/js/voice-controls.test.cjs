const { test } = require('node:test');
const assert = require('node:assert/strict');
const { S } = require('../../static/chat/state.js');
const { barHeight, createCall } = require('../../static/chat/voice.js');

function setup(overrides = {}) {
  Object.assign(S, {
    config: { call: true }, currentId: 'open', modelId: 'picked', threadContext: 'context',
    threadMemoryOff: true, pendingProject: null, loading: false, sending: false,
    pendingCreate: null, input: { value: 'unsent' }, pendingAttachments: [{ name: 'draft' }],
    drafts: new Map(), draftFiles: new Map(), activeRun: { status: 'running' }, ...overrides,
  });
  const log = [], sessions = [], dictation = { active: false };
  let view;
  const call = createCall({
    createVoiceSession({ onEvent }) {
      sessions.push(onEvent);
      return {
        start: payload => log.push(payload), pause: () => log.push('pause'), resume: () => log.push('resume'),
        end: () => log.push('end'), interrupt: () => log.push('interrupt'), bind: id => log.push({ bind: id }),
      };
    },
    render: data => { view = data; }, dictation,
    sidebar: { sessionProject: () => S.pendingProject },
    picker: { currentEffort: () => 'high', askForModel: send => log.push({ send }), setHint: text => log.push(text) },
    panels: { enabledTools: () => ['web_search'] },
    sync: { setThreadUrl: id => log.push(id), async reconcileThread() { log.push('refresh'); } },
  });
  return { call, log, sessions, dictation, view: () => view };
}

test('one tap uses the chosen settings, not the draft or the running agent', async () => {
  const { call, log, sessions, view } = setup();
  await call.start();
  await call.start();
  assert.deepEqual(log, [{ thread_id: 'open', model: 'picked', tools: ['web_search'], context: 'context',
    reasoning_effort: 'high', memory_off: true, kind: 'chat', project_id: null, host_id: null, paused: false }]);
  const emit = sessions[0];
  emit({ type: 'ready' });
  assert.equal(view().state, 'listening');
  emit({ type: 'caption', text: 'hidden', role: 'user' });
  assert.equal(view().caption, '');
  emit({ type: 'state', state: 'speaking' });
  call.interrupt();
  call.toggleCaptions();
  emit({ type: 'caption', text: 'private', role: 'user' });
  assert.equal(view().caption, 'You: private');
  call.togglePause();
  emit({ type: 'state', state: 'reconnecting' });
  assert.deepEqual(view(), { state: 'paused', captions: true, caption: '' });
  call.togglePause();
  emit({ type: 'state', state: 'listening' });
  assert.equal(view().state, 'listening');
  call.end();
  assert.deepEqual(log.slice(1), ['interrupt', 'pause', 'resume', 'end']);
  assert.equal(S.input.value, 'unsent');
  assert.deepEqual(S.activeRun, { status: 'running' });
});

test('first handoff binds the blank project once and carries the unsent draft and files', async () => {
  const { call, log, sessions } = setup({ currentId: null, pendingProject: { host_id: 7, project_id: 9 } });
  await call.start();
  assert.deepEqual([log[0].thread_id, log[0].kind, log[0].host_id, log[0].project_id], [null, 'project', 7, 9]);
  S.input.value = 'still typing';
  sessions[0]({ type: 'bound', thread_id: 'created' });
  sessions[0]({ type: 'bound', thread_id: 'created' });
  assert.deepEqual(log.slice(1), ['created', 'refresh']);
  assert.equal(S.currentId, 'created');
  assert.equal(S.pendingProject, null);
  assert.equal(S.drafts.get('created'), 'still typing');
  assert.equal(S.draftFiles.get('created'), S.pendingAttachments);
  assert.deepEqual(S.createdFrom, { key: 'p:7:9', id: 'created' });
  call.threadChanged('created');
  assert.equal(call.active, true);
  sessions[0]({ type: 'bound', thread_id: 'other' });
  assert.equal(S.currentId, 'created');
  assert.equal(call.active, false);
});

test('a message typed in the blank chat keeps the call, another chat ends it and says so', async () => {
  const { call, log } = setup({ currentId: null, createdFrom: { key: null, id: 'older' } });
  await call.start();
  S.createdFrom = { key: null, id: 'typed' };
  call.threadChanged('typed');
  assert.equal(call.active, true);
  assert.deepEqual(log.at(-1), { bind: 'typed' });
  call.threadChanged('older');
  assert.equal(call.active, false);
  assert.match(log.at(-2), /^Call ended/);
  S.createdFrom = { key: null, id: 'older' };
  S.currentId = null;
  await call.start();
  call.threadChanged('older');
  assert.equal(call.active, false);
});

test('a bar is flat in silence, moves with quiet speech and never outgrows its slot', () => {
  assert.equal(barHeight(0), 0);
  assert.ok(barHeight(0.02) > 0.3 && barHeight(0.02) < barHeight(0.1));
  assert.equal(barHeight(1), 1);
});

test('a handoff refreshes the chat without a toast, a failed one says why', async () => {
  const { call, log, sessions } = setup();
  await call.start();
  sessions[0]({ type: 'notice' });
  sessions[0]({ type: 'notice', text: 'Not sent: That task has ended.' });
  assert.deepEqual(log.slice(1), ['refresh', 'Not sent: That task has ended.', 'refresh']);
  call.end();
});

test('a dead voice shows its captions', async () => {
  const { call, sessions, view } = setup();
  await call.start();
  sessions[0]({ type: 'notice', text: 'The voice is not answering.', captions: true });
  sessions[0]({ type: 'caption', role: 'assistant', text: 'Hi.' });
  assert.equal(view().caption, 'Fuse: Hi.');
  call.end();
});

test('switching chats ends the call and late events cannot retarget its replacement', async () => {
  const { call, sessions, log } = setup({ currentId: null });
  await call.start();
  call.threadChanged(null);
  await call.start();
  sessions[0]({ type: 'bound', thread_id: 'stale' });
  sessions[0]({ type: 'ended' });
  assert.equal(S.currentId, null);
  assert.equal(call.active, true);
  sessions[1]({ type: 'error', text: 'Unavailable' });
  sessions[1]({ type: 'ended' });
  assert.deepEqual(log.slice(-2), ['Unavailable', 'end']);
  assert.equal(call.active, false);
});

test('unavailable, dictating, or awaiting a picker choice never starts recording or sends a draft', async () => {
  const { call, sessions, dictation, log } = setup({ config: { call: false } });
  await call.start();
  S.config.call = true;
  dictation.active = true;
  await call.start();
  dictation.active = false;
  S.modelId = '';
  await call.start();
  assert.deepEqual(log.at(-1), { send: false });
  assert.equal(sessions.length, 0);
});
