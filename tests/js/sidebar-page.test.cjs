const { test } = require('node:test');
const assert = require('node:assert/strict');
const { historyPage, listUnits } = require('../../static/chat/sidebar/render.js');

test('paging keeps special rows in order without consuming slots or truncating sync', () => {
  const items = [
    { id: 'a' }, { id: 'b', pinned: true }, { id: 'c' }, { id: 'd' },
    { draft: 'p:1:2' }, { id: 'e', running: true }, { id: 'f', waiting: true }, { id: 'g' },
  ];
  const ids = (size) => historyPage(items, size, 'g').map((item) => item.id ?? item.draft);
  assert.deepEqual(ids(1), ['a', 'b', 'p:1:2', 'e', 'f', 'g']);
  assert.deepEqual(ids(3), ['a', 'b', 'c', 'd', 'p:1:2', 'e', 'f', 'g']);
  assert.equal(items.length, 8);
});

test('sidebar signatures skip sync metadata but keep theme-specific fields', () => {
  const layout = ([block], draw) => draw(block, () => '');
  const sig = (item, row = {}) => listUnits([{ type: 'thread', item: { id: 'a', ...item }, row }], layout)[0].sig;
  const initial = sig({});
  assert.equal(sig({ revision: 2, model: 'other' }), initial);
  for (const key of ['snippet', 'pinned', 'schedule_id', 'project_color', 'host_alias', 'remote_path', 'thread_id', 'color']) {
    assert.notEqual(sig({ [key]: 'changed' }), initial, key);
  }
  for (const key of ['icon', 'grouped', 'waiting', 'unread', 'meta', 'chip', 'archived', 'spin']) {
    assert.notEqual(sig({}, { [key]: 'changed' }), initial, key);
  }
});
