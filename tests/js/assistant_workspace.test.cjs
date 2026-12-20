const { test } = require('node:test');
const assert = require('node:assert/strict');
const workspace = () => import('../../static/assistant/app/workspace.js');

test('a return after more than 30 minutes hides earlier rows, not the next exchange', async () => {
  const { workspaceWindow, windowStart } = await workspace();
  const stale = (ms, updated_at) => {
    const tab = workspaceWindow();
    const reply = { id: 'last', role: 'assistant' };
    if (ms !== null) reply.endedAt = new Date(now - ms).toISOString();
    tab.accept({ messages: [reply], updated_at }, now);
    return tab.boundary === 'last';
  };
  for (const minutes of [5, 10, 30]) assert.equal(stale(minutes * 60000), false);
  assert.equal(stale(1800001), true);
  assert.equal(stale(null, ago(60)), true);
  const messages = [{ id: 'old' }, { id: 'last' }];
  assert.equal(windowStart(messages, 'last'), 2);
  messages.push({ id: 'new' });
  assert.deepEqual(messages.slice(windowStart(messages, 'last')), [{ id: 'new' }]);
  assert.equal(windowStart(messages, 'rolled-out'), 0);
  assert.equal(windowStart(messages, ''), 0);
});

const now = Date.parse('2026-12-20T18:00:00Z');
const ago = minutes => new Date(now - minutes * 60000).toISOString();
const pair = (id, minutes, elapsedMs = 0) => [
  { id: `u${id}`, role: 'user' },
  { id: `a${id}`, role: 'assistant', endedAt: ago(minutes), elapsedMs },
];
const snapshot = (...messages) => ({ messages, updated_at: messages.at(-1).endedAt });

test('a new device and a device returning after 45 minutes see the same two recent turns as desktop', async () => {
  const { workspaceWindow, windowStart } = await workspace();
  const prior = snapshot(...pair(1, 120));
  const recent = snapshot(...prior.messages, ...pair(2, 8), ...pair(3, 2));
  const desktop = workspaceWindow();
  const idle = workspaceWindow();
  idle.accept(prior, now - 45 * 60000);
  idle.leave(now - 45 * 60000);
  desktop.accept(prior, now - 9 * 60000);
  assert.equal(windowStart(prior.messages, desktop.boundary), prior.messages.length);
  idle.enter(now);
  for (const device of [desktop, workspaceWindow(), idle]) {
    device.accept(recent, now);
    const visible = recent.messages.slice(windowStart(recent.messages, device.boundary));
    assert.deepEqual(visible.map(m => m.id), ['u2', 'a2', 'u3', 'a3']);
  }
});

test('History stays in the tab that opened it; background refresh never changes the other tab', async () => {
  const { workspaceWindow } = await workspace();
  const t = snapshot(...pair(1, 80), ...pair(2, 5));
  const history = workspaceWindow(), other = workspaceWindow();
  history.accept(t, now);
  history.restore();
  other.accept(t, now);
  assert.equal(history.boundary, '');
  assert.equal(other.boundary, 'a1');
  const next = snapshot(...t.messages, ...pair(3, 1));
  for (const tab of [other, history]) tab.accept(next, now);
  assert.equal(history.boundary, '');
  assert.equal(other.boundary, 'a1');
  history.leave(now);
  history.enter(now + 31 * 60000);
  history.accept(next, now + 31 * 60000);
  assert.equal(history.boundary, 'a3');
});

test('use the latest inactivity gap, not a sliding 30-minute crop or a model setting change', async () => {
  const { workspaceWindow } = await workspace();
  const t = snapshot(...pair(1, 110), ...pair(2, 65), ...pair(3, 35), ...pair(4, 6));
  const tab = workspaceWindow();
  tab.accept(t, now);
  assert.equal(tab.boundary, 'a1');
  const old = { ...t, updated_at: ago(0) };
  const later = now + 25 * 60000;
  tab.accept(old, later);
  assert.equal(tab.boundary, 'a1', 'do not blank an open reading view');
  tab.leave(now);
  tab.enter(later);
  tab.accept(old, later);
  assert.equal(tab.boundary, 'a4');
  assert.equal(tab.peek, true, 'hidden results must not be marked read');
});

test('a long running turn stays paired with its question and never counts as inactivity', async () => {
  const { workspaceWindow } = await workspace();
  const t = snapshot(...pair(1, 120), ...pair(2, 55), ...pair(3, 1, 50 * 60000));
  for (const status of ['running', 'queued', 'completed']) {
    const tab = workspaceWindow();
    const run = { message_id: 'a3', status, created_at: ago(51) };
    tab.accept({ ...t, run }, now);
    assert.equal(tab.boundary, 'a1');
  }
});

test('returning from a cached tab peeks before accepting a turn that finished while hidden', async () => {
  const { workspaceWindow } = await workspace();
  const t = snapshot(...pair(1, 100), ...pair(2, 45));
  const active = { ...t, run: { id: 'run', status: 'running', message_id: 'a2', created_at: ago(50) } };
  const tab = workspaceWindow();
  assert.equal(tab.peek, true);
  tab.accept(active, now - 48 * 60000);
  tab.leave(now - 47 * 60000);
  assert.equal(tab.accept(t, now), false);
  tab.enter(now);
  tab.accept(active, now, true);
  assert.equal(tab.boundary, 'a1');
  assert.equal(tab.peek, true);
  tab.accept(t, now);
  assert.equal(tab.boundary, 'a2');
  tab.restore();
  assert.equal(tab.peek, false);
});

test('an expired History view drops archive pages even if the live window contains only new work', async () => {
  const { workspaceWindow } = await workspace();
  const tab = workspaceWindow();
  tab.restore();
  tab.leave(now - 31 * 60000);
  tab.enter(now);
  assert.equal(tab.accept(snapshot(...pair(3, 2)), now), true);
  assert.equal(tab.expanded, false);
  assert.equal(tab.boundary, '');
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
