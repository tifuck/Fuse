const { test } = require('node:test');
const assert = require('node:assert/strict');
const { S } = require('../../static/chat/state.js');
const { createView, resetAgentView } = require('../../static/chat/agents/view.js');

test('child timer reads never stack; mutations get one trailing read, cancelled on navigation', async () => {
  const reads = [];
  const noop = () => {};
  const view = createView({
    net: { sendSyncView: noop, api: (path, { signal }) => new Promise(resolve => reads.push({ signal, resolve })) },
    live: { setAgentsOpen: () => { S.agentsOpen = true; }, syncAgentLiveDock: noop, agentLive: () => true },
    turns: { renderQueue: noop }, traces: { reconcileBgTraces: noop },
  });
  Object.assign(S, { root: { querySelector: () => null }, agentsViewGen: 0, jobsRows: [], completedJobs: new Map() });
  const snapshot = content => ({ id: 'child', status: 'running', event_cursor: 10, message: { content }, messages: [] });
  const opening = view.showAgent('child');
  await view.pollAgentView({ poll: true });
  assert.equal(reads.length, 1);
  reads[0].resolve(snapshot('opened'));
  await opening;
  assert.equal(reads.length, 1);

  const polling = view.pollAgentView({ poll: true });
  view.pollAgentView();
  view.pollAgentView();
  assert.equal(reads.length, 2);
  reads[1].resolve(snapshot('before navigation'));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(reads.length, 3);
  resetAgentView(true);
  assert.equal(reads[2].signal.aborted, true);
  reads[2].resolve(snapshot('late'));
  await polling;
  assert.equal(S.agentRun.message.content, 'before navigation');
});
