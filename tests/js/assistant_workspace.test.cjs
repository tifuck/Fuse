const { test } = require('node:test');
const assert = require('node:assert/strict');
const workspace = () => import('../../static/assistant/app/workspace.js');

test('a return after more than 30 minutes hides earlier rows, not the next exchange', async () => {
  const { returning, windowStart } = await workspace();
  const now = Date.parse('2026-11-11T13:00:00Z');
  for (const minutes of [5, 10, 30]) assert.equal(returning({ at: now - minutes * 60000 }, null, now), false);
  assert.equal(returning({ at: now - 1800001 }, null, now), true);
  assert.equal(returning(null, '2026-11-11T12:00:00Z', now), true);
  const messages = [{ id: 'old' }, { id: 'last' }];
  assert.equal(windowStart(messages, 'last'), 2);
  messages.push({ id: 'new' });
  assert.deepEqual(messages.slice(windowStart(messages, 'last')), [{ id: 'new' }]);
  assert.equal(windowStart(messages, 'rolled-out'), 0);
  assert.equal(windowStart(messages, ''), 0);
});

test('the final answer excludes narration, tool progress and delivered work', async () => {
  const { finalAnswer } = await workspace();
  assert.equal(finalAnswer({ content: 'Legacy' }), 'Legacy');
  const segments = [{ type: 'content', text: 'Checking' }, { type: 'tool' }, { type: 'content', text: 'Running' },
    { type: 'delivery' }, { type: 'reasoning', text: 'private' }];
  assert.equal(finalAnswer({ segments, content: 'Checking Running' }), '');
  segments.push({ type: 'content', text: 'Seven' }, { type: 'content', text: ' backups.' });
  assert.equal(finalAnswer({ segments }), 'Seven backups.');
});

test('an approved awaiting handoff replaces the draft without changing other delivery modes', async () => {
  const { handoffState, summarizes } = await workspace();
  const p = { action: 'send_to_chat', args: { chat: 'abcde' }, label: 'Check', sig: 'sample', id: 'one' };
  const msg = { tools: [{ name: 'run_code', output: { proposals: [p] } }] };
  assert.equal(summarizes(p), true);
  assert.equal(handoffState(msg, { one: { state: 'busy', confirm: true } }, new Map()), 'sending');
  assert.equal(handoffState(msg, { one: { state: 'busy', confirm: false } }, new Map()), '');
  const receipts = { one: { state: 'done' } };
  const jobs = new Map([['one', { delegation: { summarize: true, summary_status: 'completed' } }]]);
  assert.equal(handoffState(msg, receipts, jobs), 'completed');
  assert.equal(handoffState(msg, receipts, new Map()), '');
  assert.equal(summarizes({ ...p, args: { mode: 'steer' } }), false);
  for (const delivery of ['background', 'detached']) assert.equal(summarizes({ ...p, args: { delivery } }), false);
  assert.equal(summarizes({ ...p, action: 'create_project', args: {} }), false);
  assert.equal(summarizes({ ...p, action: 'watch' }), false);
});

test('the rail groups only actionable and running work, retaining separate decision targets', async () => {
  const { activityGroups } = await workspace();
  const project = { id: 7, name: 'Game' };
  const origin = { project, title: 'Backups', public_id: 'xyz', kind: 'run', ref: 'root' };
  const board = { moving: [origin] };
  const needs = ['unread', 'notice', 'followup', 'held', 'failed'].map(kind => ({ ...origin, kind }));
  const workers = [{ kind: 'worker', ref: 'root', delegation: { id: 'one', status: 'running' } }];
  const [attention, running] = activityGroups(needs, workers, board);
  assert.equal(attention.length, 1);
  assert.deepEqual(attention[0].rows.map(r => r.label), ['On hold', 'Failed']);
  assert.notEqual(attention[0].rows[0].key, attention[0].rows[1].key);
  assert.equal(running[0].project, 'Game');
  assert.equal(running[0].rows[0].title, 'Backups');
});
