// The prompt library's tiles (composer/prompt-tiles.js) draw before the
// catalog loads, so they must say what the catalog holds.
const { test } = require('node:test');
const assert = require('node:assert/strict');

test('the library tiles match the catalog: ids, names, icons and prompt counts, in order', async () => {
  const { TILES } = await import('../../static/chat/composer/prompt-tiles.js');
  const { CATALOG } = await import('../../static/chat/composer/prompt-catalog.js');
  assert.deepEqual(TILES, CATALOG.categories.map((cat) => ({ id: cat.id, name: cat.name, icon: cat.icon, count: cat.prompts.length })));
});
