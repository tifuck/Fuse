// Composer logic: draft saves (composer/drafts.js), @ / path / slash
// completion (composer-complete.js), the project folder listing behind it
// (composer/slash.js), inline marks (composer/marks.js), spell tokenizing
// (composer-spell.js) and the prompt library's fields and composition
// (composer/library-core.js).
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { resolve } = require('node:path');
const vm = require('node:vm');
const { S } = require('../../static/chat/state.js');
const { createDrafts } = require('../../static/chat/composer/drafts.js');
const { createSlash } = require('../../static/chat/composer/slash.js');

const noop = () => {};
const tick = () => new Promise((resolve) => setImmediate(resolve));
// Draft saves are debounced on window timers; tests fire them by hand.
const timers = [];
global.window = { setTimeout: (fn) => timers.push(fn), clearTimeout: noop, addEventListener: noop };
const fire = () => timers.splice(0).forEach((fn) => fn());

function script(names, extra = {}) {
  const world = { console, ...extra };
  world.window = world;
  world.globalThis = world;
  for (const name of names) vm.runInNewContext(readFileSync(resolve(__dirname, '../../static', name), 'utf8'), world);
  return world;
}
const complete = script(['composer-complete.js']).FuseComposerComplete;
const spell = script(['composer-lexicon.js', 'composer-spell.js'], {
  setTimeout, clearTimeout, Uint8Array, TextDecoder, localStorage: { getItem: () => null, setItem: noop },
}).FuseComposerSpell;
const library = () => import('../../static/chat/composer/library-core.js');

test('a failed draft save is retried only while it is still the newest text', async () => {
  const sent = [];
  const replies = [];
  const net = { api: (_url, opts) => { sent.push(JSON.parse(opts.body).text); return new Promise((resolve, reject) => replies.push({ resolve, reject })); } };
  S.drafts = new Map();
  createDrafts({ net, input: {}, sidebar: {}, sync: {} });
  S.drafts.save('t1', 'old');
  fire();
  S.drafts.save('t1', 'newer');
  fire();
  assert.deepEqual(sent, ['old'], 'a second PUT cannot overtake the first');
  replies[0].reject(new Error('offline'));
  await tick();
  assert.deepEqual(sent, ['old', 'newer'], 'the pending edit follows even when the first PUT failed');
  replies[1].resolve({});
  await tick();
  fire();
  assert.deepEqual(sent, ['old', 'newer'], 'an older failure is not retried over newer text');
  S.drafts.save('t1', 'latest');
  fire();
  replies[2].reject(new Error('offline'));
  await tick();
  fire();
  assert.deepEqual(sent, ['old', 'newer', 'latest', 'latest']);
});

test('a sync snapshot that predates an in-flight draft save does not overwrite it', async () => {
  const replies = [];
  const net = { api: () => new Promise((resolve, reject) => replies.push({ resolve, reject })) };
  class Drafts extends Map { remote(key, text) { return text ? super.set(key, text) : super.delete(key); } }
  Object.assign(S, { drafts: new Drafts(), currentId: 't1', input: { value: 'typed' }, stash: new Map() });
  const drafts = createDrafts({ net, input: { syncComposer: noop, resizeInput: noop, syncEmptyComposer: noop }, sidebar: { renderHistory: noop }, sync: {} });
  S.drafts.set('t1', 'typed');
  S.drafts.save('t1', 'typed');
  fire();
  drafts.acceptDrafts({ t1: 'older' });
  drafts.applyRemoteDraft('t1', 'older');
  assert.equal(S.drafts.get('t1'), 'typed');
  assert.equal(S.input.value, 'typed');
  replies[0].resolve({});
  await tick();
  drafts.acceptDrafts({ t1: 'from another device' });
  assert.equal(S.drafts.get('t1'), 'from another device');
  assert.equal(S.input.value, 'from another device');
});

test('a draft saved after a sync read began, or before its own echo, outlasts older server text', async () => {
  const replies = [];
  const net = { api: () => new Promise((resolve) => replies.push(resolve)) };
  class Drafts extends Map { remote(key, text) { return text ? super.set(key, text) : super.delete(key); } }
  Object.assign(S, { drafts: new Drafts(), currentId: 't1', input: { value: 'typed' }, stash: new Map() });
  const drafts = createDrafts({ net, input: { syncComposer: noop, resizeInput: noop, syncEmptyComposer: noop }, sidebar: { renderHistory: noop }, sync: {} });
  const since = performance.now();
  S.drafts.set('t1', 'typed');
  S.drafts.save('t1', 'typed');
  fire();
  replies[0]();
  await tick();
  drafts.acceptDrafts({ t1: 'older' }, since);
  drafts.applyRemoteDraft('t1', 'older', 'another tab');
  assert.equal(S.input.value, 'typed', 'neither the snapshot nor an event before the echo predating the save wins');
  drafts.applyRemoteDraft('t1', 'typed', S.draftOrigin);
  drafts.applyRemoteDraft('t1', 'from another device', 'another tab');
  assert.equal(S.input.value, 'from another device');
  drafts.acceptDrafts({ t1: 'later' }, performance.now());
  assert.equal(S.input.value, 'later');
});

test('completion triggers: path only for known paths, @ for mentions, / for slash', () => {
  assert.equal(complete.trigger('and/', 4, { traces: [], listing: null, attachments: [] }), null, 'no path without a known path');
  assert.equal(complete.trigger('./src', 5, { traces: [], listing: null }).kind, 'path');
  assert.equal(complete.trigger('/hel', 4, {}).kind, 'slash');
  const ctx = { listing: { path: '/proj', entries: [{ name: 'src', kind: 'dir' }] } };
  const t = complete.trigger('src/', 4, ctx);
  assert.equal(t.kind, 'path');
  assert.ok(complete.items(t, ctx).some((r) => r.insert.endsWith('/src')));
  assert.equal(complete.joinPath('/root/fuse/', 'src'), '/root/fuse/src');
  assert.equal(complete.trigger('```bash\ncat @src', 16, ctx), null, 'no completion inside a fenced block');
  assert.equal(complete.trigger('~~~\n```\ncat src/', 16, ctx), null, 'another fence character does not close it');
  assert.equal(complete.trigger('```bash\nx\n```\n@', 15, ctx).kind, 'at', 'a closed fence ends the block');
});

test('completion reads only the word at the caret after a long paste', () => {
  const prefix = 'x'.repeat(8000) + '\t';
  const text = prefix + 'plain @src elsewhere';
  assert.equal(complete.wordAt(text, prefix.length), '');
  assert.equal(complete.trigger(text, prefix.length + 5, {}), null);
  const mention = complete.trigger(text, prefix.length + 10, {});
  assert.equal(mention.start, prefix.length + 6);
  assert.equal(mention.query, 'src');
});

test('@ completes skills by bare slug, even with an empty query', () => {
  const ctx = { projects: [{ project_name: 'fuse', remote_path: '/root/fuse', host_alias: 'local' }],
    skills: [{ slug: 'ponytail', description: 'style' }], traces: [], attachments: [], threads: [] };
  const t = complete.trigger('@', 1, ctx);
  assert.equal(t.kind, 'at');
  assert.ok(complete.items(t, ctx).some((r) => r.kind === 'skill' && r.insert === 'ponytail'));
  const rows = complete.items(complete.trigger('please run @pony', 16, ctx), ctx);
  assert.equal(rows[0].insert, 'ponytail', 'a slug, not /slug');
});

test('path completion: a known path matches from a segment start; the best twelve come in sort order', () => {
  const traces = Array.from({ length: 40 }, (_, i) => ({ path: `/srv/app/src/mod${i % 2}/file${i}.py`, cwd: '/srv/app' }));
  const ctx = { traces, listing: null, attachments: [] };
  assert.equal(complete.trigger('see src/mo', 10, ctx).kind, 'path');
  assert.equal(complete.trigger('see rc/mo', 9, ctx), null, 'not from inside a segment');
  const rows = Array.from(complete.items({ kind: 'path', query: 'src/mod1' }, ctx), (r) => String(r.text));
  const want = traces.map((t) => t.path).filter((p) => p.includes('src/mod1')).sort((a, b) => a.localeCompare(b)).slice(0, 12);
  assert.deepEqual(rows, want);
  // A new list (a call was added) is indexed again.
  const more = traces.concat([{ path: '/srv/app/docs/guide.md' }]);
  assert.equal(complete.trigger('see docs/gu', 11, ctx), null);
  assert.equal(complete.trigger('see docs/gu', 11, { ...ctx, traces: more }).kind, 'path');
});

test('a project folder is listed when a palette first needs it, then shared by its chats until stale', async () => {
  const calls = [];
  const replies = [];
  const net = { api: (url, opts) => { calls.push([url, JSON.parse(opts.body).path]); return new Promise((resolve) => replies.push(resolve)); } };
  const listing = { path: '/srv/app', entries: [{ name: 'src', kind: 'dir' }] };
  const app = { host_id: 7, project_id: 1, remote_path: '/srv/app' };
  const other = { host_id: 8, project_id: 2, remote_path: '/srv/web' };
  let bound = app;
  const field = { value: '', selectionStart: 0, setAttribute: noop, removeAttribute: noop };
  Object.assign(S, { config: { vault: 'open' }, messages: [], pendingAttachments: [], threads: [], projects: [], allModels: [],
    SLASH_COMMANDS: [], slashMenu: null, slashList: null, composerInCode: false, input: field, form: { contains: () => true }, projectListingCache: null });
  global.document = { activeElement: field };
  window.FuseComposerComplete = global.FuseComposerComplete = complete;
  const now = Date.now;
  try {
    const slash = createSlash({ net, sidebar: { sessionProject: () => bound }, input: {}, library: {}, context: {}, panels: {}, perms: {}, picker: {}, sync: {}, turns: {} });
    const type = (text) => { field.value = text; field.selectionStart = text.length; slash.renderComposerSuggestions(); };
    slash.refreshProjectListing();
    type('fix the loader');
    type('/help');
    type('see https://x.io/a');
    assert.equal(calls.length, 0, 'opening the chat, prose, a command and a URL list nothing');
    type('look at @');
    type('look at @s');
    assert.deepEqual(calls, [['/hosts/7/browse', '/srv/app']], 'the first @ lists the folder, once');
    // Another chat is open when the listing arrives: kept for the folder, not shown there.
    bound = other;
    slash.refreshProjectListing();
    replies[0](listing);
    await tick();
    assert.equal(S.projectListingCache, null);
    bound = { ...app, project_id: 3 };
    slash.refreshProjectListing();
    assert.equal(S.projectListingCache.entries[0].name, 'src', 'a chat on the same folder shows it at once');
    type('see src/');
    assert.equal(calls.length, 1, 'and does not list it again');
    Date.now = () => now() + 6 * 60 * 1000;
    type('see src/a');
    assert.equal(calls.length, 2, 'a stale listing is read again when a palette needs it');
  } finally {
    Date.now = now;
    delete window.FuseComposerComplete;
    delete global.FuseComposerComplete;
    delete global.document;
  }
});

test('composer marks: plain paragraphs skip the parse, a reused parse draws the same, marks stay in order', async () => {
  const { marksHtml } = await import('../../static/chat/composer/marks.js');
  const plain = 'Fix teh loader\nso it reads  the file\n\nthen the tests & docs > notes';
  const issues = [{ start: 4, end: 7 }];
  // An unmatched backtick sends the last paragraph through the parse, which must agree.
  assert.equal(marksHtml(plain + '`', issues).html, marksHtml(plain, issues).html + '`');
  const mark = (i, s) => `<span class="chat-misspell" data-i="${i}">${s}</span>`;
  assert.deepEqual(marksHtml('ab cd\nef', [{ start: 0, end: 2 }, { start: 3, end: 5 }, { start: 6, end: 8 }]).parts,
    [mark('0:2', 'ab') + ' ' + mark('3:5', 'cd') + '\n', mark('6:8', 'ef')]);
  assert.equal(marksHtml('ab cd\nef', [{ start: 3, end: 7 }]).parts.length, 1, 'a mark across a newline keeps its lines together');
  // Each text of an edit draws the same from the last call's parses as from fresh ones.
  let text = 'Intro **bold** and `code`\n\nsecond _em_ para\n\nthird [link](https://x.io) ~~gone~~';
  for (const [at, insert] of [[0, 'x'], [5, '**'], [30, '`'], [12, '\n\n'], [text.length, ' *y*']]) {
    const next = text.slice(0, at) + insert + text.slice(at);
    marksHtml(text);
    const warm = marksHtml(next);
    marksHtml('unrelated');
    assert.deepEqual(warm, marksHtml(next), JSON.stringify(next));
    text = next;
  }
});

test('prompt history skips slash commands and duplicates', () => {
  const rows = Array.from(complete.history({ prompts: ['/undo last', 'Build the dock', '/help', 'Build the dock'] }), String);
  assert.deepEqual(rows, ['Build the dock']);
});

test('spell tokens: technical terms are skipped, prose words are checked', () => {
  const words = ["doesn't", 'js', 'ui', 'is', "we're", 'defaced'];
  const skipped = ['OAuth', 'iOS', 'PostgreSQL', 'useEffect', 'API', 'HTTP', 'LLM', 'PR', 'C++', '.gitignore', 'k8s', 'i18n',
    'a11y', 'NaN', 'app/web/chat.py', '`fooobar`', 'PR #12', 'JIRA-123', 'v1.0.2', '#c5df88', 'https://fuse.example.com/chat',
    'glm-5.3-flash', 'gpt-4o', 'claude-3-5', 'gpt-4o-mini', "O'Brien", 'a1b2c3d', '你好', '!!!'];
  const kind = (input) => (spell.tokenize(input).find((t) => t.text === input) || spell.tokenize(input)[0]).kind;
  for (const input of words) assert.equal(kind(input), 'word', input);
  for (const input of skipped) assert.equal(kind(input), 'skip', input);
});

test('spell check: hyphens split, slash commands and fences skip, the current word waits', () => {
  const english = new Set(["doesn't", 'well', 'known', 'state', 'of', 'the', 'art', 'keep', 'last', 'hour', 'is', 'fox']);
  // Arrays from the script's realm are copied into this one for deepEqual.
  const issues = (text, caret) => Array.from(spell.check(text, { ready: true, english, caret }), (i) => String(i.word));
  const wordsOf = (text) => Array.from(spell.tokenize(text).filter((t) => t.kind === 'word'), (t) => String(t.text));
  assert.deepEqual(wordsOf('state-of-the-art'), ['state', 'of', 'the', 'art']);
  assert.deepEqual(issues('well-knonw '), ['knonw']);
  const tokens = spell.tokenize('/compact keep the last hour');
  assert.deepEqual([String(tokens[0].text), tokens[0].kind], ['/compact', 'skip']);
  assert.deepEqual(issues('/compact keep the last hour'), []);
  assert.ok(spell.tokenize('```js\nconsle.log\n```').every((t) => t.kind === 'skip'));
  assert.deepEqual(issues('```js\nconsle.log\n```'), []);
  assert.deepEqual(issues('js '), []);
  assert.deepEqual(issues('teh', 3), [], 'the word under the caret is not flagged yet');
  assert.deepEqual(issues('teh fox', 7), ['teh']);
});

test('spelling keeps punctuation and possessives outside fixes, skips identifiers and accented words', () => {
  const text = "‘teh’ _wrold_ dont. meessage’s don’t café naïve fooo_bar abc.def `errror` https://teh.invalid";
  const issues = spell.check(text, { ready: true, english: new Set() });
  assert.deepEqual(Array.from(issues, (i) => text.slice(i.start, i.end)), ['teh', 'wrold', 'dont', 'meessage']);
  for (const issue of issues) assert.equal(issue.word, text.slice(issue.start, issue.end));
});

test('spelling ranks close corrections from the shipped dictionary without a time cutoff', () => {
  const data = require('node:zlib').gunzipSync(readFileSync(resolve(__dirname, '../../static/dict/en-US.bin.gz')));
  const english = new Set(data.toString().trim().toLowerCase().split('\n'));
  const examples = { teh: 'the', Helo: 'Hello', wrold: 'world', speling: 'spelling', becuase: 'because',
    dont: "don't", recieve: 'receive', accomadate: 'accommodate', enviorment: 'environment', spelchek: 'spellcheck' };
  for (const [typo, word] of Object.entries(examples)) {
    const choices = spell.suggest(typo, english);
    assert.equal(choices[0], word, typo);
    assert.equal(new Set(choices).size, choices.length);
  }
  assert.deepEqual(Array.from(spell.suggest('teh', english)), ['the']);
  assert.equal(spell.suggest('qzxxvzz', english).length, 0);
});

test('the spell dictionary loads when typing starts, not at mount, and then marks words', async () => {
  const words = Array.from({ length: 45000 }, (_, i) => 'w' + i).concat(['hello', 'fox']).join('\n');
  const fetched = [];
  const listeners = {};
  const input = { value: '', selectionStart: 0, offsetParent: {}, addEventListener: (type, fn) => { (listeners[type] ||= []).push(fn); } };
  const loaded = script(['composer-lexicon.js', 'composer-spell.js'], {
    setTimeout, clearTimeout, Uint8Array, TextDecoder, localStorage: { getItem: () => null, setItem: noop },
    requestAnimationFrame: noop, cancelAnimationFrame: noop,
    fetch: async (url) => { fetched.push(url); return { ok: true, arrayBuffer: async () => new TextEncoder().encode(words).buffer }; },
  }).FuseComposerSpell;
  loaded.mount({ input });
  listeners.focus.forEach((fn) => fn());
  await tick();
  assert.equal(loaded.dictStatus(), 'idle');
  assert.equal(fetched.length, 0);
  // Sent before the dictionary exists: learned once it does.
  loaded.rebuildLearned(['hello fox']);
  input.value = 'helo fox ';
  input.selectionStart = input.value.length;
  listeners.input.forEach((fn) => fn());
  assert.equal(loaded.dictStatus(), 'loading');
  while (loaded.dictStatus() === 'loading') await tick();
  assert.equal(loaded.dictStatus(), 'ready');
  assert.equal(fetched.length, 1);
  assert.deepEqual(Array.from(loaded.check('helo fox w44999 ', { caret: -1 }), (i) => String(i.word)), ['helo']);
  loaded.learnFromSent('helo helo');
  assert.equal(loaded.check('helo').length, 1, 'one sent message does not teach a typo');
  loaded.learnFromSent('helo fox');
  assert.equal(loaded.check('helo').length, 0, 'repeated terms are learned for this conversation');
  assert.deepEqual(Array.from(loaded.suggest('helllo')), ['hello']);
  loaded.rebuildLearned([]);
  assert.equal(loaded.check('helo').length, 1);
});

test('spell predicates', () => {
  assert.equal(spell.isSlugWithDigit('gpt-4o'), true);
  assert.equal(spell.isSlugWithDigit('well-known'), false);
  assert.equal(spell.isInteriorCapital('OAuth'), true);
  assert.equal(spell.isAcronym('API'), true);
  assert.equal(spell.isAcronym('NaN'), false);
  assert.equal(spell.isCamel('useEffect'), true);
  assert.equal(spell.isAlnumAbbrev('k8s'), true);
});

test('prompt fields: required blanks stay literal, defaults fill, edits shift later fields', async () => {
  const { fillFields, shiftFields, hasBlank, firstBlank } = await library();
  const { text, fields } = fillFields('A: {{Name}}\nB: {{Where|here}}.');
  assert.equal(text, 'A: {{Name}}\nB: here.');
  assert.deepEqual(fields.map((f) => [text.slice(f.start, f.end), f.required]), [['{{Name}}', true], ['here', false]]);
  const typed = text.replace('{{Name}}', 'Ann');
  const next = shiftFields(fields, text, typed);
  assert.equal(typed.slice(next[1].start, next[1].end), 'here');
  assert.equal(next[0].required, false, 'a typed blank is filled');
  const before = 'one AAAA two BBBB end';
  const two = [{ start: 4, end: 8, required: false }, { start: 13, end: 17, required: false }];
  assert.deepEqual(shiftFields(two, before, 'one AABBB end'), [], 'an edit across a boundary drops the fields it cuts');
  const after = 'one AAAABBBB end';
  assert.deepEqual(shiftFields(two, before, after).map((f) => after.slice(f.start, f.end)), ['AAAA', 'BBBB']);
  assert.equal(hasBlank('x {{Name}} y'), true);
  assert.equal(firstBlank('x {{Name}} y'), 'Name');
  assert.equal(hasBlank('x here y'), false);
});

test('composePrompt appends the mode rules and only modifiers valid for it; the shipped catalog composes cleanly', async () => {
  const { composePrompt, fillFields, hasBlank } = await library();
  const catalog = {
    footers: { audit: { text: 'RULES' }, act: { text: 'ACT' } },
    modifiers: [{ id: 'sub', modes: ['audit'], text: 'SUB' }, { id: 'terse', modes: ['audit', 'act'], text: 'TERSE' }],
  };
  assert.equal(composePrompt(catalog, { body: 'BODY' }, 'audit', ['sub', 'terse']), 'BODY\n\nRULES\n\nSUB\n\nTERSE');
  assert.equal(composePrompt(catalog, { body: 'BODY' }, 'act', ['sub', 'terse']), 'BODY\n\nACT\n\nTERSE');
  const { CATALOG } = await import('../../static/chat/composer/prompt-catalog.js');
  for (const cat of CATALOG.categories) {
    for (const p of cat.prompts) {
      for (const mode of p.modes) {
        const { text } = fillFields(composePrompt(CATALOG, p, mode, CATALOG.modifiers.map((m) => m.id)));
        assert.equal(/\{\{[^{}]*\|/.test(text), false, `${p.id} left a default unresolved`);
        assert.equal(hasBlank(text), p.needs_input, `${p.id} blank flag`);
      }
    }
  }
});

test('machine stats: load stays white to 50%, turns amber, red from 95%; rates read short', async () => {
  const { loadTone, shortRate } = await import('../../static/chat/hoststats.js');
  assert.equal(loadTone(0), '');
  assert.equal(loadTone(50), '');
  assert.match(loadTone(56), /var\(--hs-hi, #fff\) 40%, currentColor/);
  assert.equal(loadTone(80), 'color-mix(in oklch, #ff453a 0%, #f5b83d)');
  assert.match(loadTone(71), /#f5b83d 40%, var\(--hs-hi, #fff\)/);
  assert.equal(loadTone(95), '#ff453a');
  assert.equal(loadTone(100), '#ff453a');
  assert.equal(loadTone(NaN), '');
  assert.deepEqual([0, 840, 999, 84_000, 1_234_567, 12_500_000, 3.4e9, -5].map(shortRate),
    ['0B', '840B', '1.0K', '84K', '1.2M', '13M', '3.4G', '0B']);
});

test('model picker: a long name keeps its first two words and a version right after them', async () => {
  const { shortModelName } = await import('../../static/chat/picker/list.js');
  assert.equal(shortModelName('Opus 5.5'), 'Opus 5.5');
  assert.equal(shortModelName('Claude Haiku'), 'Claude Haiku');
  assert.equal(shortModelName('DeepSeek V4.1 Flash 0528'), 'DeepSeek V4.1');
  assert.equal(shortModelName('Claude Opus 4.5 Thinking'), 'Claude Opus 4.5');
  assert.equal(shortModelName('Ornith 1.5 35B A3B Abliterated.i1'), 'Ornith 1.5');
  assert.equal(shortModelName('  GPT-5.1   Codex Max '), 'GPT-5.1 Codex');
  assert.equal(shortModelName('Kimi-K2.5-Instruct-Turbo-0905'), 'Kimi-K2.5');
  assert.equal(shortModelName('Qwen3-Coder-480B-A35B-Instruct'), 'Qwen3-Coder-480B');
  assert.equal(shortModelName('Supercalifragilistic'), 'Supercalifragilistic');
  assert.equal(shortModelName(''), '');
});

test('machine stats: a new sample glides in eased out and lands exactly', async () => {
  const { glide } = await import('../../static/chat/hoststats.js');
  assert.equal(glide(10, 90, 0), 10);
  assert.equal(glide(10, 90, 0.5), 80);
  assert.equal(glide(10, 90, 1), 90);
  assert.equal(glide(10, 90, 3), 90);
  assert.equal(glide(90, 10, -1), 90);
});

test('machine stats: recent samples draw right-aligned in their box, clamped to the top', async () => {
  const { sparkPoints } = await import('../../static/chat/hoststats.js');
  assert.equal(sparkPoints([0, 100], 100, 30, 10), '28.7,9.0 30.0,1.0');
  assert.equal(sparkPoints([150], 100, 30, 10), '30.0,1.0');
  assert.equal(sparkPoints([], 100, 30, 10), '');
});

test('machine stats: the details card lists memory, storage, disk and network, skipping what the sample lacks', async () => {
  const { detailRows } = await import('../../static/chat/hoststats.js');
  const gb = 2 ** 30;
  assert.deepEqual(detailRows({ cpu: 11.4, mem: [2.6 * gb, 16 * gb], net: [1.2e6, 12e3], disk: [0.4, 0, 84e3], vol: [41 * gb, 120 * gb] }), [
    ['CPU', '', '11%'],
    ['Memory', '2.6 GB of 16 GB', '16%'],
    ['Storage', '41 GB of 120 GB', '34%'],
    ['Disk', 'R 0B/s  W 84K/s', '0%'],
    ['Network', '↓ 1.2M/s  ↑ 12K/s', ''],
  ]);
  assert.deepEqual(detailRows({ cpu: 3, mem: [1, 0], net: [0, 0] }).map((row) => row[0]), ['CPU', 'Memory', 'Network']);
});

test('machine stats: recent load reads as block characters, clamped to the scale', async () => {
  const { loadBlocks } = await import('../../static/chat/hoststats.js');
  assert.equal(loadBlocks([0, 50, 100, 140, -3]), '▁▅██▁');
  assert.equal(loadBlocks([]), '');
});

test('code blocks: a message splits into prose and code and joins back; carets map both ways', async () => {
  const { splitBlocks, joinBlocks, locate, offsetOf, fenceTrigger } = await import('../../static/chat/composer/blocks-core.js');
  const msg = 'Look:\n```bash\nls -la\npwd\n```\nthen\n\nmore';
  const parts = splitBlocks(msg);
  assert.deepEqual(parts.map((p) => [p.kind, p.text, p.lang]), [['text', 'Look:', undefined], ['code', 'ls -la\npwd', 'bash'], ['text', 'then\n\nmore', undefined]]);
  assert.equal(joinBlocks(parts), msg);
  for (const p of parts) assert.equal(msg.slice(p.start, p.end), p.text);
  assert.deepEqual(locate(parts, msg.indexOf('pwd')), { index: 1, offset: 7 });
  assert.deepEqual(locate(parts, msg.indexOf('bash')), { index: 1, offset: 0 }, 'the fence line snaps into the code');
  assert.equal(offsetOf(parts, 2, 4), msg.indexOf('then') + 4);
  assert.deepEqual(splitBlocks('no fences here').length, 1);
  // Empty prose around a block adds no lines; an empty block keeps one.
  const bare = [{ kind: 'text', text: '' }, { kind: 'code', text: '', lang: '' }, { kind: 'text', text: '' }];
  assert.equal(joinBlocks(bare), '```\n\n```');
  assert.deepEqual(splitBlocks('```\n\n```').map((p) => [p.kind, p.text]), [['text', ''], ['code', ''], ['text', '']]);
  assert.deepEqual(joinBlocks(bare, { index: 1, offset: 0 }), { value: '```\n\n```', caret: 4 });
  assert.deepEqual(joinBlocks([{ kind: 'text', text: 'a' }, { kind: 'code', text: 'x', lang: 'py' }, { kind: 'text', text: 'b' }], { index: 2, offset: 1 }),
    { value: 'a\n```py\nx\n```\nb', caret: 15 });
  assert.equal(splitBlocks('```js\nunclosed').at(-2).text, 'unclosed');
  assert.deepEqual(fenceTrigger('hi\n```', 6), { insert: '\n\n```', caret: 7 });
  assert.equal(fenceTrigger('a ```', 5), null, 'only a fence alone on its line');
  assert.equal(fenceTrigger('```x', 3), null, 'only with the caret at the end of the line');
  // Code containing triple or quadruple backticks uses a longer fence so it round-trips.
  const nested = 'Intro\n````md\n```js\nconst x = 1;\n```\n````\nOutro';
  const nestedParts = splitBlocks(nested);
  assert.deepEqual(nestedParts.map((p) => [p.kind, p.text, p.lang]), [
    ['text', 'Intro', undefined],
    ['code', '```js\nconst x = 1;\n```', 'md'],
    ['text', 'Outro', undefined],
  ]);
  assert.equal(joinBlocks(nestedParts), nested);
  assert.deepEqual(
    joinBlocks(nestedParts, { index: 1, offset: 6 }),
    { value: nested, caret: nested.indexOf('const x') }
  );
  const deeper = [{ kind: 'text', text: '' }, { kind: 'code', text: '````\nhi\n````', lang: '' }, { kind: 'text', text: '' }];
  const deeperOut = joinBlocks(deeper);
  assert.equal(deeperOut, '`````\n````\nhi\n````\n`````');
  assert.deepEqual(splitBlocks(deeperOut).map((p) => [p.kind, p.text]), [['text', ''], ['code', '````\nhi\n````'], ['text', '']]);
});

test('stash saves and deletes stay protected against older sync snapshots and remote events', async () => {
  const replies = [];
  const net = { api: () => new Promise((resolve) => replies.push(resolve)) };
  class Drafts extends Map { remote(key, text) { return text ? super.set(key, text) : super.delete(key); } }
  Object.assign(S, { drafts: new Drafts(), currentId: 't1', input: { value: '' }, stash: new Map() });
  const drafts = createDrafts({ net, input: { syncComposer: noop, resizeInput: noop, syncEmptyComposer: noop }, sidebar: { renderHistory: noop }, sync: {} });
  // Stash save lands after a sync read began: that older snapshot must not drop it.
  const since = performance.now();
  const saving = S.stash.save('stash:a', 'keep me');
  S.stash.set('stash:a', 'keep me');
  drafts.acceptDrafts({}, since);
  assert.equal(S.stash.get('stash:a'), 'keep me');
  replies[0]({});
  await saving;
  drafts.acceptDrafts({}, since);
  assert.equal(S.stash.get('stash:a'), 'keep me');
  drafts.applyRemoteDraft('stash:a', '', 'other-tab');
  assert.equal(S.stash.get('stash:a'), 'keep me');
  // Own echo clears unechoed; then another device's delete applies.
  drafts.applyRemoteDraft('stash:a', 'keep me', S.draftOrigin);
  drafts.applyRemoteDraft('stash:a', '', 'other-tab');
  assert.equal(S.stash.has('stash:a'), false);
  // In-flight delete must not be resurrected by an older sync snapshot.
  S.stash.set('stash:b', 'old');
  S.stash.delete('stash:b');
  const deleting = S.stash.save('stash:b', '');
  drafts.acceptDrafts({ 'stash:b': 'old' }, performance.now());
  assert.equal(S.stash.has('stash:b'), false);
  replies[1]({});
  await deleting;
});
