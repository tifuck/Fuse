// The prompt library's tiles (composer/prompt-tiles.js, a classic script) draw
// before the catalog loads, so they must say what the catalog holds.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const vm = require('node:vm');

test('the library tiles match the catalog: ids, names, icons and prompt counts, in order', async () => {
  const world = {};
  world.window = world;
  vm.runInNewContext(readFileSync(resolve(__dirname, '../../static/chat/composer/prompt-tiles.js'), 'utf8'), world);
  const { TILES, tilesHtml } = world.FusePromptTiles;
  const { CATALOG } = await import('../../static/chat/composer/prompt-catalog.js');
  assert.deepEqual(JSON.parse(JSON.stringify(TILES)), CATALOG.categories.map((cat) => ({ id: cat.id, name: cat.name, icon: cat.icon, count: cat.prompts.length })));
  assert.equal((tilesHtml().match(/data-library-cat=/g) || []).length, CATALOG.categories.length);
  assert.match(tilesHtml(), /Fix &amp; build/);
});
