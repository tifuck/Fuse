// Sidebar list paint (static/chat/sidebar/render.js): the units a paint keys,
// keeps or redraws, read from a theme's list layout without drawing a row.
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { listUnits, searchMatches } = require('../../static/chat/sidebar/render.js');

const ROWS = new Set(['thread', 'draft', 'project']);
let drawn = 0;
// A theme that draws headings itself, rows through drawRow, and puts project
// rows last (as a theme may regroup them).
function theme(blocks, drawRow = (block, draw) => draw()) {
  const ordered = [...blocks.filter((b) => b.type !== 'project'), ...blocks.filter((b) => b.type === 'project')];
  return ordered.map((b) => (ROWS.has(b.type) ? drawRow(b, () => { drawn += 1; return `<div>${b.item.title || b.item.name}</div>`; }) : `<p>${b.text}</p>`)).join('');
}
const thread = (id, title) => ({ type: 'thread', item: { id, title }, row: { on: false } });

test('a sidebar paint keys rows by what they are and signs them by what they show, in the theme\'s order', () => {
  drawn = 0;
  const blocks = [
    { type: 'kicker', text: 'Pinned' }, thread('a', 'One'), { type: 'kicker', text: 'More' }, { type: 'kicker', text: 'Older' },
    { type: 'project', item: { host_id: 2, id: 7, name: 'Proj' }, row: {} }, thread('b', 'Two'), { type: 'draft', item: { draft: '', title: 'Hi' }, row: {} },
  ];
  const units = listUnits(blocks, theme);
  assert.equal(drawn, 0);
  assert.deepEqual(units.map((u) => u.key), ['html:<p>Pinned</p>', 'thread:a', 'html:<p>More</p><p>Older</p>', 'thread:b', 'draft:', 'project:2:7']);
  assert.deepEqual(units.map((u) => u.draw()), ['<p>Pinned</p>', '<div>One</div>', '<p>More</p><p>Older</p>', '<div>Two</div>', '<div>Hi</div>', '<div>Proj</div>']);
  // The same row again signs the same; a changed one keeps its key, not its sign.
  const again = listUnits([thread('a', 'One'), thread('b', 'Two, renamed')], theme);
  assert.equal(again[0].sig, units[1].sig);
  assert.equal(again[1].key, units[3].key);
  assert.notEqual(again[1].sig, units[3].sig);
});

test('a search holds every word in any order, best matches first, and keeps the last hits while typing', () => {
  const rows = [
    { id: 'a', title: 'Fix sidebar search', updated_at: '1' },
    { id: 'b', title: 'Sidebar', project_name: 'search', updated_at: '3' },
    { id: 'c', title: 'Other', updated_at: '4' },
  ];
  const hit = { id: 'd', title: 'Notes', snippet: '…the sidebar search broke', updated_at: '5' };
  // Typing: known rows by title, project or host, plus last hits whose preview still holds the words.
  assert.deepEqual(searchMatches('SEARCH  sidebar', { active: 'sidebar', hits: [hit], rows }).map((i) => i.id), ['b', 'a', 'd']);
  // Answered: the server's hits, the ones showing more words first.
  assert.deepEqual(searchMatches('search sidebar', { active: 'search sidebar', hits: [hit, rows[0]], rows }).map((i) => i.id), ['a', 'd']);
});

test('live events for non-sidebar thread kinds never add them to the list', async () => {
  const { createThreads } = await import('../../static/chat/sidebar/threads.js');
  const { S } = await import('../../static/chat/state.js');
  S.threads = [];
  S.archivedThreads = [];
  const threads = createThreads({ render: { renderHistory() {} }, spinners: { currentThreadBusy: () => false } });
  for (const kind of ['assistant', 'internal']) {
    threads.upsertLocal({ id: 'hidden', kind, title: 'Hidden', revision: 2, updated_at: '2026-11-29T10:00:00Z' });
    threads.upsertLocal({ id: 'hidden', kind, archived: true });
  }
  assert.deepEqual(S.archivedThreads, []);
  assert.deepEqual(S.threads, []);
});

test('a row signs the same while only its age text moves on: the age clock redraws that', () => {
  const aged = (at, text) => ({ type: 'thread', item: { id: 'a', title: 'One' }, row: { on: false, age: { at, text, unread: false, title: '' } } });
  const sig = (block) => listUnits([block], theme)[0].sig;
  assert.equal(sig(aged('2026-11-29T10:00:00Z', '1m')), sig(aged('2026-11-29T10:00:00Z', '2m')));
  assert.notEqual(sig(aged('2026-11-29T10:00:00Z', '1m')), sig(aged('2026-11-29T10:05:00Z', '1m')));
});

test('the filter menu offers each live project once, by name then machine, and a pick narrows the sessions', async () => {
  const { createProjects } = await import('../../static/chat/sidebar/projects.js');
  const { S } = await import('../../static/chat/state.js');
  const session = (id, project_id, project_name) => ({ id, kind: 'project', project_id, project_name, host_id: 1, host_alias: 'web' });
  Object.assign(S, {
    projectSort: 'recent', projectFilter: '',
    projects: [
      { id: 1, host_id: 1, host_alias: 'web', name: 'shop' },
      { id: 2, host_id: 2, host_alias: 'lab', name: 'shop' },
      { id: 3, host_id: 1, host_alias: 'web', name: 'old', archived: true },
    ],
    // The list of projects has not caught up with api yet.
    threads: [session('a', 1, 'shop'), session('b', 4, 'api'), { id: 'c', kind: 'chat' }],
  });
  let sort;
  let list;
  global.window = {};
  try {
    const projects = createProjects({
      overlays: { showPop: (_anchor, groups) => { [sort, list] = groups.map((group) => group.items); } },
      render: { historyIcons: () => ({ folder: '<svg></svg>' }), renderHistory() {}, runningFirst: () => 0 },
    });
    const rows = () => { projects.projectFilterMenu(null); return list.map((item) => [item.label, item.note, item.checked]); };
    assert.deepEqual(rows(), [['All projects', undefined, true], ['api', 'web', false], ['shop', 'lab', false], ['shop', 'web', false]]);
    list[3].run();
    assert.deepEqual(projects.projectSessionList().map((item) => item.id), ['a']);
    assert.deepEqual(rows().map(([, , on]) => on), [false, false, false, true]);
    sort[1].run();
    assert.deepEqual([S.projectSort, S.projectFilter], ['project', '1:1'], 'a new order keeps the filter');
  } finally {
    delete global.window;
    Object.assign(S, { projectSort: 'recent', projectFilter: '', projects: [], threads: [] });
  }
});

test('a search read still on the way when the search closes does not fill the lists again', async () => {
  const { createRender } = await import('../../static/chat/sidebar/render.js');
  const { S } = await import('../../static/chat/state.js');
  const timers = [];
  global.window = { setTimeout: (fn) => timers.push(fn), clearTimeout: () => {} };
  let answer;
  const net = { api: () => new Promise((resolve) => { answer = resolve; }) };
  Object.assign(S, { searchGen: 0, searchThreads: [], searchArchived: [], searchProjects: [], historyQuery: 'qa' });
  try {
    const render = createRender({ net, sync: { showFailure() {} } });
    render.queueSearch();
    timers.splice(0).forEach((fn) => fn());
    S.historyQuery = '';
    render.resetSearchLists();
    answer({ threads: [{ id: 'a', running: true }], archived: [], projects: [] });
    await new Promise((resolve) => setImmediate(resolve));
    assert.deepEqual(S.searchThreads, []);
  } finally {
    delete global.window;
  }
});
