// Settings search (static/settings-search.js): a setting is found by any
// word of its name, help, options or keywords, typed as a prefix, with one
// wrong letter forgiven in longer words.
const { test } = require('node:test');
const assert = require('node:assert/strict');

const search = () => import('../../static/settings-search.js');

test('an option of a setting finds the setting', async () => {
  const { matches, words } = await search();
  const row = words('Default permissions The mode a new chat starts in. Ask Auto Bypass');
  assert.equal(matches(words('bypass'), row), true);
  assert.equal(matches(words('BYP'), row), true);
  assert.equal(matches(words('permissions bypass'), row), true);
  assert.equal(matches(words('bypass sounds'), row), false);
});

test('words match by prefix only, with one typo forgiven from five letters', async () => {
  const { matches, words } = await search();
  const row = words('Notifications alerts');
  assert.equal(matches(words('ifications'), row), false);
  assert.equal(matches(words('notifcations'), row), true);
  assert.equal(matches(words('alrt'), row), false);
  assert.equal(matches(words('alrts'), row), true);
});
