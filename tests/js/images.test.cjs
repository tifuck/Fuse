// The Images window's groups (static/chat/images-core.js): the pictures of
// the transcript on screen, by the agent that viewed them.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { createMediaCheck, imageGroups, viewedIn } = require('../../static/chat/images-core.js');

const pic = (id, extra = {}) => ({ id, name: 'read_file', path: `/srv/${id}.png`, status: 'done', image: { mime: 'image/png', preview_url: `/x/${id}` }, ...extra });

test('only finished read_file calls that came back as a picture count', () => {
  const messages = [{ tools: [pic('a'), pic('b', { status: 'running' }), pic('c', { status: 'error' }), { id: 'd', name: 'read_file', path: '/srv/d.txt', status: 'done' },
    { id: 'e', name: 'grep', status: 'done', image: {} }] }, null, { tools: [pic('f')] }];
  assert.deepEqual(viewedIn(messages).map((trace) => trace.id), ['a', 'f']);
});

test('streamed media checks only the live reply and its steered prefixes until the next snapshot', () => {
  let reads = 0;
  const old = { get id() { reads++; return 'old'; }, get tools() { reads++; return []; } };
  const prefix = { id: 'prefix', tools_live: true, tools: [] };
  const live = { id: 'live', tools: [pic('a', { status: 'running' })] };
  const messages = [old, prefix, live];
  const unchanged = createMediaCheck((rows) => viewedIn(rows).map((trace) => trace.id).join(','));
  assert.equal(unchanged(messages, live.id, false), false);
  reads = 0;
  live.content = 'more text';
  assert.equal(unchanged(messages, live.id, true), true);
  assert.equal(reads, 0);
  live.tools[0].status = 'done';
  assert.equal(unchanged(messages, live.id, true), false);
  prefix.tools = [pic('b')];
  assert.equal(unchanged(messages, live.id, true), false);
  assert.equal(unchanged(messages, live.id, true), true);
  assert.equal(unchanged([...messages], live.id, true), false);
  assert.equal(unchanged(messages, live.id, false), false);
});

test('the main view holds main, then each subagent with pictures, oldest first', () => {
  const rows = [
    { id: 'new', description: 'Check the logs', images: [pic('n1')] },
    { id: 'none', description: 'Read the docs', images: [] },
    { id: 'old', description: '  ', images: [pic('o1'), { id: 'o2' }] },
  ];
  const groups = imageGroups({ messages: [{ tools: [pic('m1')] }], rows, agent: null });
  assert.deepEqual(groups.map((group) => [group.key, group.label, group.list.map((trace) => trace.id)]),
    [['main', 'Main agent', ['m1']], ['old', 'Subagent', ['o1']], ['new', 'Check the logs', ['n1']]]);
  assert.ok(groups.every((group) => group.list.every((trace) => trace.name === 'read_file')), 'row pictures read as read_file calls');
  assert.deepEqual(imageGroups({ messages: [], rows: [{ id: 'x' }], agent: null }), [], 'no pictures, no groups');
});

test("a subagent's view holds only its own pictures", () => {
  const groups = imageGroups({ messages: [{ tools: [pic('m1')] }], rows: [{ id: 'c', images: [pic('row')] }],
    agent: { id: 'c', label: 'Audit', messages: [{ tools: [pic('seed')] }, { tools: [pic('live')] }] } });
  assert.deepEqual(groups.map((group) => [group.key, group.label, group.list.map((trace) => trace.id)]), [['c', 'Audit', ['seed', 'live']]]);
  assert.deepEqual(imageGroups({ messages: [{ tools: [pic('m1')] }], rows: [], agent: { id: 'c', messages: [] } }), [], 'still loading: nothing, not main');
});
