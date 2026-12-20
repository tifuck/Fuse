// Assistant avatar (static/assistant/avatar/): catalog ids shared with
// Python, normalize rules, and that every style x animal x state renders a
// small, inert SVG.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const avatar = () => import('../../static/assistant/avatar/render.js');
const models = () => import('../../static/assistant/avatar/models.js');
const catalogJson = () => JSON.parse(fs.readFileSync(path.join(__dirname, '../../static/assistant/avatar/catalog.json'), 'utf8'));

test('catalog.json is the same set of ids as the JS catalog', async () => {
  const { catalog } = await avatar();
  const { FAVORITES, NAMES } = await models();
  const json = catalogJson();
  assert.deepEqual(Object.keys(json), ['v', 'styles', 'animals', 'palettes', 'accessories', 'motions', 'favorites', 'names']);
  assert.equal(json.v, 1);
  assert.deepEqual(json.styles, ['dot', 'cube', 'bit', 'bitpunk', 'punk', 'ansi', 'typeset', 'unicode', 'story']);
  for (const key of ['styles', 'animals', 'palettes', 'accessories', 'motions']) assert.deepEqual(json[key], catalog.ids[key], key);
  assert.deepEqual(json.motions, ['lively', 'calm', 'still']);
  assert.equal(json.accessories[0], 'none');
  assert.ok(json.palettes.includes('custom'));
  assert.ok(json.animals.length >= 43);
  assert.deepEqual(json.favorites, FAVORITES);
  assert.deepEqual(json.names, NAMES);
  assert.ok(json.names.length >= 30 && json.names.every((n) => typeof n === 'string' && n.length <= 12));
  for (const a of json.favorites.animals) assert.ok(json.animals.includes(a), a);
  for (const s of json.favorites.styles) assert.ok(json.styles.includes(s), s);
  assert.deepEqual(catalog.palettes.map((p) => p.id), json.palettes);
  assert.ok(catalog.palettes.every((p) => p.label) && catalog.animals.every((a) => a.label));
});

test('every vector model has a distinct closed silhouette, two complete eyelids and an idle performance', async () => {
  const { ANIMALS } = await models();
  const { render } = await avatar();
  const { styles } = catalogJson();
  const bodies = new Set(), routines = new Set();
  for (const [animal, a] of Object.entries(ANIMALS)) {
    assert.match(a.body, /^M[MLHVQCAZ0-9 .-]+Z$/, animal);
    assert.match(a.color, /^#[a-f0-9]{6}$/, animal);
    assert.ok(!bodies.has(a.body), animal);
    bodies.add(a.body);
    assert.ok(a.period >= 3 && a.period <= 7, animal);
    const signature = [a.trick, a.blink, a.period].join('/');
    assert.ok(!routines.has(signature), animal);
    routines.add(signature);
    for (const style of styles) {
      const svg = render({ animal, style }, 'idle');
      assert.doesNotMatch(svg, /undefined|NaN|scale\(/, animal);
      assert.ok(svg.includes(a.body) && svg.includes('lids-' + a.blink), animal);
      assert.match(svg, /class="show"><(?:path|g|circle) [^>]+>/, animal);
      for (const phase of ['open-eyes', 'mid-eyes', 'closed-eyes']) {
        assert.equal(svg.split('class="' + phase + '"').length - 1, 2, animal + ' ' + phase);
      }
    }
  }
});

test('retired styles preserve saved values but never change the artwork', async () => {
  const { render, normalize, catalog } = await avatar();
  for (const style of catalog.ids.styles) {
    const spec = { style, animal: 'bunny', palette: 'sky', accessory: 'bow' };
    assert.equal(normalize(spec).style, style);
    assert.equal(render(spec, 'idle', { uid: 'a' }).replace('av-' + style, 'av-story'),
      render({ ...spec, style: 'story' }, 'idle', { uid: 'a' }));
  }
});

test('normalize fills defaults and drops anything not in the catalog', async () => {
  const { normalize } = await avatar();
  const { palettes } = catalogJson();
  const defaults = { v: 1, style: 'dot', animal: 'cat', palette: palettes[0], accessory: 'none', motion: 'lively' };
  for (const bad of [null, undefined, 'cat', 7, true, [], ['dot']]) assert.deepEqual(normalize(bad), defaults, String(bad));
  assert.deepEqual(normalize({}), defaults);
  assert.deepEqual(normalize({ v: 9, style: 'bit', animal: 'frog', palette: 'mint', accessory: 'crown', motion: 'calm', name: 'x', svg: '<svg/>' }),
    { v: 1, style: 'bit', animal: 'frog', palette: 'mint', accessory: 'crown', motion: 'calm' });
  assert.deepEqual(normalize({ style: 'BIT', animal: 'dragon', palette: 3, accessory: 'toString', motion: '__proto__' }), defaults);
  assert.deepEqual(normalize({ palette: 'mint', body: '#aabbcc', accent: '#112233' }), { ...defaults, palette: 'mint' });
  assert.deepEqual(normalize({ palette: 'custom', body: '#AABBCC', accent: '#11223z' }), { ...defaults, palette: 'custom', body: '#aabbcc' });
  for (const body of ['#abc', 'aabbcc', '#aabbcc ', ' #aabbcc', '#aabbccdd', 'red', 'url(#x)', 7, null])
    assert.equal(normalize({ palette: 'custom', body }).body, undefined, String(body));
  assert.ok(JSON.stringify(normalize({ palette: 'custom', body: '#ffffff', accent: '#000000', accessory: 'headphones', animal: 'axolotl', style: 'bitpunk', motion: 'still' })).length < 300);
});

const inert = (svg) => !/<script|\son[a-z]+\s*=|href\s*=|url\((?!#)|javascript:/i.test(svg);

test('every style x animal x state renders a small, inert svg', async () => {
  const { render, catalog, STATES } = await avatar();
  let max = 0;
  for (const style of catalog.ids.styles) for (const animal of catalog.ids.animals) for (const state of STATES) {
    const svg = render({ style, animal }, state, { uid: 't' });
    assert.match(svg, /^<svg [^>]*viewBox="0 0 120 120"[^>]*>[\s\S]+<\/svg>$/, style + ' ' + animal + ' ' + state);
    assert.ok(svg.includes('av-' + style) && svg.includes('st-' + state), style + ' ' + animal + ' ' + state);
    assert.ok(inert(svg), style + ' ' + animal + ' ' + state);
    max = Math.max(max, svg.length);
  }
  assert.ok(max < 12000, 'largest render ' + max);
});

test('live state changes keep a single character and the same facial drawings', async () => {
  const { render, catalog, STATES } = await avatar();
  const options = { uid: 'stage', live: true };
  for (const animal of catalog.ids.animals) {
    const idle = render({ animal }, 'idle', options);
    assert.ok(inert(idle) && idle.length < 12000, animal);
    for (const state of STATES) {
      const svg = render({ animal }, state, options);
      assert.equal(svg.replace('st-' + state, 'st-idle'), idle, animal + ' ' + state);
      if (state !== 'idle') assert.equal(svg.split('class="signal cue-' + state + '"').length - 1, 1);
    }
    const error = render({ animal }, 'error');
    assert.ok(error.includes('class="signal cue-error"') && !error.includes('cue-needs'), animal);
    assert.equal(error.split('class="rest"')[1].split('class="affection"')[0],
      idle.split('class="rest"')[1].split('class="affection"')[0], animal);
  }
});

test('every accessory, palette and motion renders in every style', async () => {
  const { render, catalog } = await avatar();
  for (const style of catalog.ids.styles) for (const animal of catalog.ids.animals) {
    const looks = new Set();
    for (const accessory of catalog.ids.accessories) {
      const svg = render({ style, animal, accessory }, 'needs', { uid: 'same' });
      looks.add(svg);
      assert.ok(inert(svg) && svg.length < 12000, style + ' ' + animal + ' ' + accessory);
    }
    assert.equal(looks.size, catalog.ids.accessories.length, style + ' ' + animal + ' distinct accessories');
    for (const palette of catalog.ids.palettes) {
      const svg = render({ style, animal, palette, body: '#336699', accent: '#ffcc00' }, 'idle');
      assert.ok(inert(svg), style + ' ' + palette);
    }
  }
  assert.match(render({ motion: 'calm' }, 'idle'), /class="av av-dot st-idle mo-calm"/);
  assert.match(render({ style: 'bit', palette: 'custom', body: '#336699' }, 'idle'), /#336699/);
  assert.doesNotMatch(render({ style: 'bit', palette: 'mint', body: '#336699' }, 'idle'), /#336699/);
});

test('retired companions still render but are never offered or shuffled in', async () => {
  const { catalog, render } = await avatar();
  const { selectableAnimals, shuffleLook } = await import('../../static/assistant/app/setup-flow.js');
  const available = selectableAnimals(catalog);
  assert.deepEqual(catalog.ids.animals.filter(id => !available.includes(id)), ['lizard', 'snake']);
  for (const animal of ['lizard', 'snake']) assert.ok(render({ animal }, 'idle').includes('kind-' + animal));
  for (const id of catalog.favorites.animals) assert.ok(available.includes(id));
  const all = { ...catalog, favorites: {} };
  const picks = available.map((_, i) => shuffleLook(all, null, () => (i + .5) / available.length).animal);
  assert.deepEqual(picks, available);
});

test('a new companion preserves motion and saves together with only changed preferences', async () => {
  const { catalog } = await avatar();
  const { startFlow, finishPatch, shuffleLook } = await import('../../static/assistant/app/setup-flow.js');
  const flow = startFlow({ name: 'Bean', avatar: { style: 'cube', animal: 'owl', motion: 'still' },
    settings: { level: 'read', involvement: 'important', features: { brief: true, push: false } } });
  assert.deepEqual(finishPatch(flow), { profile: { setup_done: true } });
  const next = shuffleLook(catalog, flow.draft.avatar, () => .1);
  assert.equal(next.style, 'story');
  assert.equal(next.motion, 'still');
  flow.draft.avatar = next;
  flow.draft.name = '  Moon ';
  flow.draft.settings.features.push = true;
  flow.draft.settings.level = 'see';
  assert.deepEqual(finishPatch(flow), { avatar: next, profile: { setup_done: true, name: 'Moon',
    settings: { level: 'see', features: { push: true } } } });
});

test('each Void portrait resolves its own local light gradients', async () => {
  const { render } = await avatar();
  const seen = new Set();
  for (const uid of ['hero', 'picker', undefined, undefined]) {
    const svg = render({ animal: 'void' }, 'idle', { uid, live: true });
    const defs = new Set(Array.from(svg.matchAll(/ id="([\w-]+)"/g), m => m[1]));
    const refs = Array.from(svg.matchAll(/url\(#([\w-]+)\)/g), m => m[1]);
    assert.ok(refs.length && refs.every(id => defs.has(id) && !seen.has(id)));
    for (const id of defs) seen.add(id);
  }
});

test('render ids come from opts.uid, sanitized, and bad input falls back', async () => {
  const { render } = await avatar();
  const a = render({ style: 'punk' }, 'idle', { uid: 'one' }), b = render({ style: 'punk' }, 'idle', { uid: 'two' });
  assert.match(a, /id="pkone"/);
  assert.match(a, /url\(#pkone\)/);
  assert.match(b, /id="pktwo"/);
  assert.match(render({ style: 'punk' }, 'idle', { uid: '"><script>' }), /id="pkscript"/);
  assert.notEqual(render({ style: 'punk' }, 'idle'), render({ style: 'punk' }, 'idle'));
  assert.match(render('nope', 'dancing', { uid: 1 }), /class="av av-dot st-idle mo-lively"/);
});
