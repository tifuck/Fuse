// Assistant page (static/assistant/app/): the pure parts. Brief links and
// markdown, board cards and requests, the avatar's state, the question and
// proposal cards, the socket reducer, live patches and the setup flow.
const { test } = require('node:test');
const assert = require('node:assert/strict');

const md = () => import('../../static/assistant/app/md.js');
const state = () => import('../../static/assistant/app/state.js');
const live = () => import('../../static/assistant/app/live.js');
const flow = () => import('../../static/assistant/app/setup-flow.js');

test('brief links: fuse:chat opens a chat, web links a tab, anything else is text', async () => {
  const { renderMarkdown, linkTarget } = await md();
  assert.deepEqual(linkTarget('fuse:chat/AbC_12-x'), { kind: 'chat', id: 'AbC_12-x' });
  assert.equal(linkTarget('fuse:chat/../x'), null);
  assert.equal(linkTarget('javascript:alert(1)'), null);
  assert.deepEqual(linkTarget('https://example.com/a'), { kind: 'web', href: 'https://example.com/a' });
  const html = renderMarkdown('[hako](fuse:chat/Hk12ab) failed. See [x](javascript:alert(1)) <b>no</b>');
  assert.match(html, /<a class="as-link" href="\/chat\?t=Hk12ab" data-chat="Hk12ab">hako<\/a> failed\./);
  assert.ok(!html.includes('javascript:'));
  assert.ok(html.includes('&lt;b&gt;no&lt;/b&gt;'));
  const web = renderMarkdown('[docs](https://example.com/d)');
  assert.match(web, /target="_blank" rel="noopener noreferrer"/);
});

test('markdown renders blocks the replies use', async () => {
  const { renderMarkdown } = await md();
  const html = renderMarkdown('# Title\n\n- one\n- [x] two\n\n\x60\x60\x60\ncode <x>\n\x60\x60\x60\n\n| a | b |\n|---|--:|\n| 1 | 2 |');
  assert.match(html, /<h1>Title<\/h1>/);
  assert.equal(renderMarkdown('## Part\n### Section\n#### A\n##### B\n###### C'), '<h2>Part</h2><h3>Section</h3><h4>A</h4><h5>B</h5><h6>C</h6>');
  assert.match(html, /<ul class="is-tight"><li><p>one<\/p><\/li><li><span class="as-task is-done"/);
  assert.match(html, /<pre tabindex="0"><code>code &lt;x&gt;<\/code><\/pre>/);
  assert.match(html, /<td style="text-align:right">2<\/td>/);
});

test('assistant links accept only valid chat ids, web, mail and artifact destinations', async () => {
  const { linkTarget } = await md();
  for (const href of ['https://docs.example/a?x=1&y=2', 'mailto:team@example.org', '/a/abc-123', '/a/abc_123/download', '/artifacts']) {
    assert.deepEqual(linkTarget(href), { kind: 'web', href });
  }
  for (const href of ['fuse:chat/Abcd?x=1', 'fuse:chat/a', '/a/../admin', '/settings', '//example.org',
    'https://[', 'https://docs.example@other.example', 'https://x.example/\x00', 'data:text/html,x', 'file:///tmp/x']) {
    assert.equal(linkTarget(href), null, href);
  }
});

test('image references never embed content or make nested links', async () => {
  const { renderMarkdown } = await md();
  const html = renderMarkdown('![<photo>](https://example.org/x?a=1&b=2) [![logo](https://inner.example)](fuse:chat/Work42) ![bad](data:text/html,x)');
  assert.match(html, /href="https:\/\/example.org\/x\?a=1&amp;b=2"/);
  assert.ok(html.includes('&lt;photo&gt;</a>'));
  assert.ok(html.includes('data-chat="Work42">logo</a> bad'));
  assert.doesNotMatch(html, /<img|inner\.example|data:text/);
});

test('fences keep the file label, language and literal code separate; open code stays plain', async () => {
  const { renderMarkdown } = await md();
  const open = '~~~js:src/view.js\n  </code><script>&';
  const closed = renderMarkdown(open + '\n~~~');
  assert.ok(closed.includes('>src/view.js</span>'));
  assert.ok(closed.includes('data-as-lang="js">  &lt;/code&gt;&lt;script&gt;&amp;</code>'));
  assert.doesNotMatch(renderMarkdown(open), /data-as-lang|<script>/);
  assert.match(renderMarkdown('~~~Python3\nx\n~~~'), /data-as-lang="python"/);
  const odd = renderMarkdown('~~~<svg>"\nhello\n~~~');
  assert.ok(odd.includes('&lt;svg&gt;&quot;'));
  assert.doesNotMatch(odd, /<svg>|data-as-lang/);
});

test('nested task state, zero-based numbering, alerts and ragged table rows survive formatting', async () => {
  const { renderMarkdown } = await md();
  const html = renderMarkdown('0. [ ] Outer\n   - [x] Inner\n\n> [!WARNING]\n> Check\n\n| A | B |\n|:-|-:|\n| short |\n| full | ok | excess |');
  assert.match(html, /<ol start="0".*aria-checked="false".*Outer.*aria-checked="true".*Inner/);
  assert.match(html, /<strong>Warning<\/strong><p>Check<\/p>/);
  assert.ok(html.includes('short</td><td style="text-align:right"></td>'));
  assert.doesNotMatch(html, /excess/);
});

const board = {
  needs: [
    { kind: 'ask', public_id: 'Ask12345', title: 'pg-api', detail: 'rm -rf /var/log/old', ref: 'ask1', actions: ['allow', 'deny', 'open'], at: '2026-11-29T10:00:00Z' },
    { kind: 'failed', public_id: 'Fail1234', title: 'hako', detail: 'Interrupted', ref: 'run9', ack: 'failed:run9', actions: ['resume', 'dismiss', 'open'], at: '2026-11-29T09:00:00Z' },
    { kind: 'unread', public_id: 'Done1234', title: 'gnome [topbar]', detail: 'Finished', ref: null, actions: ['open'], at: '' },
    { kind: 'held', public_id: 'Held1234', title: 'q', detail: '1 queued', ref: null, actions: ['send', 'open'], at: '' },
    { kind: 'notice', public_id: null, title: 'Fuse was updated', detail: '', ref: 3, actions: ['dismiss'], at: '' },
  ],
  moving: [{ kind: 'run', public_id: 'Run12345', title: 'bench', detail: 'Working', ref: 'r1', actions: ['stop', 'open'], at: '' }],
};

test('card actions: destructive allow and stop hold to confirm; held opens; requests use chat routes', async () => {
  const { cardActions, actionRequest } = await state();
  const [ask, failed, , held, notice] = board.needs;
  assert.deepEqual(cardActions(ask).map((a) => [a.id, Boolean(a.hold)]), [['allow', true], ['deny', false]]);
  assert.equal(cardActions({ ...ask, detail: 'ls -la' })[0].hold, false);
  assert.deepEqual(cardActions(failed).map((a) => a.id), ['resume', 'dismiss']);
  assert.deepEqual(cardActions(held).map((a) => a.id), ['open']);
  assert.deepEqual(cardActions(board.moving[0]), [{ id: 'stop', label: 'Stop', hold: true }]);
  assert.deepEqual(cardActions(board.needs[2]).map((a) => a.id), ['open']);
  assert.deepEqual(actionRequest(ask, 'allow'), { url: '/chat/threads/Ask12345/permissions/ask1', body: { action: 'allow' } });
  assert.deepEqual(actionRequest(failed, 'resume'), { url: '/chat/runs/run9/resume', body: null });
  assert.deepEqual(actionRequest(board.moving[0], 'stop'), { url: '/chat/runs/r1/cancel', body: null });
  assert.deepEqual(actionRequest(notice, 'dismiss'), { url: '/chat/notices/3/dismiss', body: null });
  assert.deepEqual(actionRequest(failed, 'dismiss'), { url: '/assistant/acks', body: { ack: 'failed:run9' } });
  assert.equal(actionRequest(notice, 'allow'), null);
});

test('overview panels: each board item lands in one panel; unknown needs fall to Notices', async () => {
  const { boardPanels } = await state();
  const odd = { kind: 'mystery', public_id: null, title: 'x', ref: null, actions: [], at: '' };
  const q = { kind: 'question', ref: 'q1', title: 'Which DB?', actions: [] };
  const panels = boardPanels([q, ...board.needs, odd], board.moving);
  const ids = (p) => panels.find((x) => x.id === p).items.map((i) => i.kind);
  assert.deepEqual(panels.map((p) => p.id), ['wait', 'failed', 'run', 'ready', 'notice']);
  assert.deepEqual(ids('wait'), ['question', 'ask', 'held']);
  assert.deepEqual(ids('failed'), ['failed']);
  assert.deepEqual(ids('run'), ['run']);
  assert.deepEqual(ids('ready'), ['unread']);
  assert.deepEqual(ids('notice'), ['notice', 'mystery']);
  assert.deepEqual(panels.filter((p) => p.keep).map((p) => p.id), ['wait', 'run']);
});

test('board fallback brief names chats as links and escapes titles', async () => {
  const { briefFallback } = await state();
  const text = briefFallback(board.needs, board.moving);
  assert.match(text, /^\[pg-api\]\(fuse:chat\/Ask12345\) is waiting for your OK\./);
  assert.match(text, /\[hako\]\(fuse:chat\/Fail1234\) failed\./);
  assert.match(text, /\[gnome \\\[topbar\\\]\]\(fuse:chat\/Done1234\) finished\./);
  assert.match(text, /\[bench\]\(fuse:chat\/Run12345\) is still working\./);
  assert.equal(briefFallback([], []), 'All quiet. Nothing needs you right now.');
});

test('avatar state: flash, thinking, needs, sleeping in quiet hours, working, idle', async () => {
  const { avatarState, inQuiet, boardFlash } = await state();
  const at = (h, m = 0) => { const d = new Date(2026, 10, 29, h, m); return d; };
  const base = { flash: null, thinking: false, waiting: 0, moving: 0, quiet: null, now: at(12) };
  assert.equal(avatarState(base), 'idle');
  assert.equal(avatarState({ ...base, moving: 2 }), 'working');
  assert.equal(avatarState({ ...base, moving: 2, waiting: 1 }), 'needs');
  assert.equal(avatarState({ ...base, moving: 2, failed: 1 }), 'error');
  assert.equal(avatarState({ ...base, waiting: 1, failed: 1 }), 'needs');
  assert.equal(avatarState({ ...base, waiting: 1, thinking: true }), 'thinking');
  assert.equal(avatarState({ ...base, thinking: true, flash: 'done' }), 'done');
  const quiet = { from: '23:00', to: '07:00' };
  assert.equal(avatarState({ ...base, quiet, now: at(2), moving: 1 }), 'sleeping');
  assert.equal(inQuiet(quiet, at(23, 30)), true);
  assert.equal(inQuiet(quiet, at(7)), false);
  assert.equal(inQuiet({ from: '09:00', to: '17:00' }, at(12)), true);
  const failedNow = { needs: [...board.needs, { kind: 'failed', ref: 'x', public_id: 'Zz123456', at: '1' }], moving: board.moving };
  assert.equal(boardFlash(board, failedNow), 'error');
  assert.equal(boardFlash(board, { needs: board.needs, moving: [] }), 'done');
  assert.equal(boardFlash(board, board), null);
});

test('question card: last unanswered ask_user, from args or a JSON result', async () => {
  const { askOf, pendingQuestion } = await state();
  const call = { id: 'c1', name: 'ask_user', args: { question: 'Keep the backup?', options: ['Keep', 'Delete', 7, ''], chat: 'Mc123456' } };
  assert.deepEqual(askOf(call), { id: 'c1', question: 'Keep the backup?', options: ['Keep', 'Delete'], chat: 'Mc123456' });
  assert.equal(askOf({ ...call, status: 'error' }), null);
  assert.equal(askOf({ id: 'c2', name: 'ask_user', output: '{"question":"Q?","options":["A","B"],"chat":"bad id!"}' }).chat, null);
  assert.equal(askOf({ id: 'c3', name: 'web_search', args: { question: 'x' } }), null);
  const msgs = [
    { id: 'm1', role: 'user', content: 'hi' },
    { id: 'm2', role: 'assistant', content: '', tools: [call] },
  ];
  assert.equal(pendingQuestion(msgs).messageId, 'm2');
  assert.equal(pendingQuestion([...msgs, { id: 'm3', role: 'user', content: '[Fuse] wake' }]).id, 'c1');
  assert.equal(pendingQuestion([...msgs, { id: 'm3', role: 'user', content: 'Keep' }]), null);
});

test('proposal card: only a complete, signed proposal; settled ones leave the list', async () => {
  const { proposalOf, threadNeeds } = await state();
  const p = { id: 'p1', action: 'send_to_chat', summary: 'Tell minecraft to keep it.', args: { chat: 'x' }, sig: 'abc' };
  assert.deepEqual(proposalOf({ output: JSON.stringify({ proposal: p }) }), p);
  assert.equal(proposalOf({ output: JSON.stringify({ proposal: { ...p, sig: '' } }) }), null);
  assert.equal(proposalOf({ output: JSON.stringify({ proposal: { ...p, action: 'rm' } }) }), null);
  assert.equal(proposalOf({ output: 'not json' }), null);
  const msgs = [{ id: 'm', role: 'assistant', tools: [{ id: 't', name: 'send_to_chat', output: JSON.stringify({ proposal: p }) }] }];
  assert.deepEqual(threadNeeds(msgs, {}).map((i) => [i.kind, i.title]), [['proposal', 'Tell minecraft to keep it.']]);
  assert.deepEqual(threadNeeds(msgs, { p1: { state: 'busy' } }).map((i) => i.ref), ['p1']);
  assert.deepEqual(threadNeeds(msgs, { p1: { state: 'failed', text: 'err' } }).map((i) => i.ref), ['p1']);
  assert.deepEqual(threadNeeds(msgs, { p1: { state: 'done', text: 'Done' } }), []);
  assert.deepEqual(threadNeeds(msgs, { p1: { state: 'dismissed' } }), []);
});

test('reducer: own run streams, ends with a flash and a re-read; other chats reach the board through assistant.board', async () => {
  const { initialModel, reduce } = await state();
  let model = initialModel({ thread: { id: 'Me123456' }, profile: { name: 'Quill' }, board });
  model.thread = { id: 'Me123456', revision: 3, run: null, messages: [{ id: 'a1', role: 'assistant', content: '', tools: [] }] };
  let out = reduce(model, { type: 'run.started', thread_id: 'Me123456', payload: { run_id: 'r', message_id: 'a1' } });
  assert.deepEqual(out.effects, ['thread']);
  assert.equal(out.model.thread.run.id, 'r');
  out = reduce(out.model, { type: 'run.started', thread_id: 'Me123456', payload: { run_id: 'r', message_id: 'a1' } });
  assert.deepEqual(out.effects, []);
  assert.equal(out.model.thread.run.status, 'running');
  out = reduce(out.model, { type: 'run.progress', thread_id: 'Me123456', payload: { message_id: 'a1', events: [{ fuse: { event: 'message.patch', content: { from: 0, text: 'Hel' } } }] } });
  assert.deepEqual(out.effects, []);
  assert.equal(out.model.thread.messages[0].content, 'Hel');
  out = reduce(out.model, { type: 'run.progress', thread_id: 'Me123456', payload: { message_id: 'a1', events: [{ fuse: { event: 'message.patch', content: { from: 9, text: 'x' } } }] } });
  assert.deepEqual(out.effects, ['thread']);
  out = reduce(out.model, { type: 'run.failed', thread_id: 'Me123456', payload: { message_id: 'a1' } });
  assert.deepEqual(out.effects, ['flash:error', 'thread']);
  assert.equal(out.model.thread.run, null);
  assert.deepEqual(reduce(model, { type: 'run.completed', thread_id: 'Other123', payload: {} }).effects, []);
  out = reduce(model, { type: 'assistant.board', payload: { board: { needs: [], moving: [] } } });
  assert.deepEqual(out.model.board, { needs: [], moving: [] });
  assert.deepEqual(out.effects, ['flash:done']);
  assert.deepEqual(reduce(out.model, { type: 'run.completed', thread_id: 'Other123', payload: {} }).effects, []);
  assert.equal(reduce(model, { type: 'assistant.updated', payload: { profile: { name: 'Pip' } } }).model.profile.name, 'Pip');
  assert.deepEqual(reduce(model, { type: 'assistant.brief', payload: { text: 'x' } }).effects, ['brief']);
});

test('live patches: segments, tools and raw deltas', async () => {
  const { applyProgress } = await live();
  const msg = { content: 'ab', segments: [{ type: 'content', text: 'ab' }], tools: [] };
  assert.equal(applyProgress(msg, { events: [{ fuse: { event: 'message.patch', content: { from: 2, text: 'cd' }, segments: { texts: [{ index: 0, from: 2, text: 'cd' }], append: [{ type: 'tool', id: 't1' }], base: 1 } } }] }), true);
  assert.equal(msg.content, 'abcd');
  assert.deepEqual(msg.segments, [{ type: 'content', text: 'abcd' }, { type: 'tool', id: 't1' }]);
  applyProgress(msg, { events: [{ fuse: { event: 'tool', id: 't1', name: 'ask_user', status: 'running' } }] });
  applyProgress(msg, { tools: [{ id: 't1', status: 'done', output: 'ok' }] });
  assert.deepEqual(msg.tools, [{ id: 't1', name: 'ask_user', status: 'done', output: 'ok' }]);
  applyProgress(msg, { events: [{ choices: [{ delta: { content: '!' } }] }] });
  assert.equal(msg.content, 'abcd!');
  assert.equal(applyProgress(msg, { events: [{ fuse: { event: 'message.patch', segments: { from: 9, items: [] } } }] }), false);
});

test('setup flow: steps save only what changed, done sets setup_done', async () => {
  const { startFlow, stepPatch, go, stepId, progress, markSaved, shuffleLook, STEPS } = await flow();
  const profile = { name: 'Quill', avatar: { v: 1, style: 'cube', animal: 'ghost', palette: 'snow', accessory: 'none', motion: 'lively' },
    settings: { level: 'read', involvement: 'important', quiet: null, features: { brief: true, push: true, answer_asks: false, memory: true } } };
  let f = startFlow(profile);
  assert.equal(stepId(f), 'meet');
  assert.equal(stepPatch('meet', f.draft, f.saved), null);
  f.draft.name = '  Pip ';
  assert.deepEqual(stepPatch('meet', f.draft, f.saved), { profile: { name: 'Pip' } });
  f = markSaved(f, { profile: { name: 'Pip' } });
  assert.equal(stepPatch('meet', f.draft, f.saved), null);
  f.draft.avatar.animal = 'frog';
  assert.deepEqual(stepPatch('look', f.draft, f.saved).avatar.animal, 'frog');
  f.draft.settings.level = 'suggest';
  assert.deepEqual(stepPatch('reach', f.draft, f.saved), { profile: { settings: { level: 'suggest' } } });
  f.draft.settings.quiet = { from: '22:00', to: '07:00' };
  assert.deepEqual(stepPatch('involve', f.draft, f.saved), { profile: { settings: { quiet: { from: '22:00', to: '07:00' } } } });
  f.draft.settings.features.answer_asks = true;
  assert.deepEqual(stepPatch('features', f.draft, f.saved), { profile: { settings: { features: { answer_asks: true } } } });
  assert.deepEqual(stepPatch('done', f.draft, f.saved), { profile: { setup_done: true } });
  assert.equal(stepId(go(f, 99)), 'done');
  assert.equal(go(f, -5).step, 0);
  assert.equal(progress(go(f, STEPS.length)), 1);
  const catalog = { ids: { styles: ['dot', 'cube'], animals: ['cat', 'ghost'], palettes: ['mint', 'custom'], accessories: ['none', 'cap'] }, favorites: { styles: ['dot'], animals: ['cat'] } };
  const look = shuffleLook(catalog, profile.avatar, () => 0.1);
  assert.deepEqual(look, { v: 1, style: 'dot', animal: 'cat', palette: 'mint', accessory: 'cap', motion: 'lively' });
});

test('a chat question from the board fills its chat and dismisses on the server', async () => {
  const { visibleNeeds, actionRequest, briefFallback } = await state();
  const item = { kind: 'question', public_id: 'Chat1234', title: 'login bug', detail: 'Fix the reset bugs too?',
    options: ['Fix both', 'Leave them'], actions: ['dismiss', 'open'], at: '2026-12-07T00:00:00Z', ref: null };
  const [card] = visibleNeeds([item]);
  assert.equal(card.fromChat, true);
  assert.deepEqual(card.question, { id: 'Chat1234', question: 'Fix the reset bugs too?', options: ['Fix both', 'Leave them'], chat: 'Chat1234' });
  assert.deepEqual(actionRequest(card, 'dismiss'), { url: '/assistant/questions/Chat1234/dismiss', body: null });
  assert.equal(briefFallback([card], []), '[login bug](fuse:chat/Chat1234) asks: Fix the reset bugs too?');
});

test('source dismissals prefer the exact board acknowledgement over chat or notice routes', async () => {
  const { actionRequest, cardActions, visibleNeeds } = await state();
  for (const kind of ['question', 'failed', 'schedule', 'followup']) {
    const ack = kind + ':event';
    const [item] = visibleNeeds([{ kind, ack, public_id: 'Chat1234', ref: 'other', actions: ['open'] }]);
    assert.ok(cardActions(item).some((a) => a.id === 'dismiss'));
    assert.deepEqual(actionRequest(item, 'dismiss'), { url: '/assistant/acks', body: { ack } });
    assert.deepEqual(visibleNeeds([item], { [ack]: { state: 'dismissed' } }), []);
  }
});

test('assistant decisions use the containing message and a declined question never revives an older one', async () => {
  const { actionRequest, pendingQuestion, threadNeeds } = await state();
  const tools = [{ name: 'ask_user', id: 'tool', question: 'Continue?', options: ['Yes', 'No'] }];
  const msgs = [{ id: 'before', role: 'assistant', tools }, { id: 'q', role: 'assistant', tools },
    { id: 'e', role: 'assistant', error: 'Interrupted' }];
  const needs = threadNeeds(msgs, {});
  const keys = ['assistant-question:q', 'assistant-error:e'];
  assert.deepEqual(needs.map((item) => actionRequest(item, 'dismiss')), keys.map((ack) => ({ url: '/assistant/acks', body: { ack } })));
  const receipts = Object.fromEntries(keys.map((ack) => [ack, { state: 'dismissed', text: 'Dismissed' }]));
  assert.equal(pendingQuestion(msgs, receipts), null);
  assert.deepEqual(threadNeeds(msgs, receipts), []);
});

test('signed proposal labels keep human targets and full message text separate from legacy summaries', async () => {
  const { actionLabel, proposalItem, traceResults } = await state();
  const text = 'Keep [draft]\nShow <all> [123]';
  const p = { id: 'p', sig: 'example', action: 'send_to_agent', summary: 'Send to “Notes [draft]” [Chat1234]: “Keep…”',
    args: { text, chat: 'Chat1234', project: 4, run_id: 'run', target: 'stamp' } };
  const dismiss = { ...p, action: 'dismiss_item', label: 'Dismiss the question in Notes', args: { ack: 'question:1', detail: 'Keep it?' } };
  const list = traceResults({ name: 'run_code', output: JSON.stringify({ proposals: [p, dismiss, { ...p, sig: '' }] }) }).proposals;
  assert.deepEqual(list.map(proposalItem).map(({ title, detail }) => [title, detail]), [['Send to “Notes [draft]”', text], [dismiss.label, 'Keep it?']]);
  assert.equal(proposalItem({ ...p, label: 'Send to Pat' }).title, 'Send to Pat');
  assert.equal(actionLabel('Queued in Notes [Chat1234]; ready.'), 'Queued in Notes; ready.');
  assert.equal(actionLabel('Rename project “Notes” [4] on QA to “Drafts”'), 'Rename project “Notes” on QA to “Drafts”');
  assert.equal(actionLabel('Created project Notes [4]. Started a new chat [Chat1234].'), 'Created project Notes. Started a new chat.');
});

test('handoff modes and watch approvals come from signed proposals; only workspace bundles link direct actions', async () => {
  const { proposalItem, traceResults } = await state();
  const p = { id: 'ap_one', sig: 'signed', action: 'watch', summary: 'Watch', args: { name: 'Build', command: 'status' } };
  const output = JSON.stringify({ proposals: [p, { ...p, sig: '' }, { ...p, action: 'stop_watch' }, { ...p, action: 'follow_chat' }], delegation_ids: ['act1', 3, ''] });
  const result = traceResults({ name: 'run_code', output });
  assert.deepEqual(result.proposals.map((p) => p.action), ['watch', 'stop_watch', 'follow_chat']);
  assert.deepEqual(result.delegationIds, ['act1']);
  assert.deepEqual(traceResults({ name: 'ask_user', output }).delegationIds, []);
  const mode = (action, args) => proposalItem({ ...p, action, args }).delivery;
  assert.equal(mode('start_chat', {}), 'await');
  assert.equal(mode('follow_chat', { delivery: 'background' }), 'background');
  assert.equal(mode('send_to_chat', { mode: 'steer' }), 'detached');
  assert.equal(mode('create_project', {}), null);
  assert.equal(mode('create_project', { text: 'Build' }), 'await');
});

test('delegations control only their own run and replace matching running rows, never another run in that chat', async () => {
  const { actionRequest, boardPanels, delegationItems } = await state();
  const run = { id: 'a', status: 'running', chat: 'Run12345', run_id: 'r1' };
  const work = delegationItems([run, { ...run, status: 'interrupted' }, { ...run, id: 'b', run_id: 'old', status: 'interrupted' },
    { ...run, id: 'c', delivery: 'detached' }, { ...run, id: 'd', run_id: '' }]);
  assert.equal(actionRequest(work.get('a'), 'stop').url, '/chat/runs/r1/cancel');
  assert.equal(actionRequest(work.get('b'), 'resume').url, '/chat/runs/old/resume');
  assert.equal(actionRequest(work.get('a'), 'resume'), null);
  assert.equal(actionRequest(work.get('c'), 'stop'), null);
  assert.equal(actionRequest(work.get('d'), 'stop'), null);
  const panels = boardPanels([], [...board.moving, { ...board.moving[0], ref: 'other' }], work);
  assert.deepEqual(panels.find((p) => p.id === 'run').items.map((i) => i.ref), ['r1', '', 'other']);
  assert.deepEqual(panels.find((p) => p.id === 'recent').items.map((i) => i.ref), ['old']);
  assert.equal(delegationItems().size, 0);
});

test('a held handoff releases or cancels only that message, not the active run', async () => {
  const { actionRequest, delegationItems } = await state();
  const held = delegationItems([{ id: 'ap_one', chat: 'Chat12345', status: 'held', delivery: 'await' }]).get('ap_one');
  assert.equal(actionRequest(held, 'release').url, '/assistant/delegations/ap_one/release');
  assert.deepEqual(actionRequest(held, 'cancel-queued'), { url: '/chat/threads/Chat12345/queue/as-ap_one', method: 'DELETE' });
  assert.equal(actionRequest(held, 'stop'), null);
});

test('watch controls check without firing, pause and disable without deleting', async () => {
  const { actionRequest, delegationItems } = await state();
  const watch = (status) => delegationItems([{ id: 'a', schedule: 'task1', status }]).get('a');
  const active = watch('watching');
  const url = '/schedules/task1';
  assert.deepEqual(actionRequest(active, 'check'), { url: url + '/check', body: {} });
  assert.deepEqual(actionRequest(active, 'pause'), { url, method: 'PATCH', body: { paused: true } });
  assert.deepEqual(actionRequest(watch('paused'), 'resume'), { url, method: 'PATCH', body: { paused: false } });
  assert.deepEqual(actionRequest(active, 'stop'), { url, method: 'PATCH', body: { enabled: false } });
  assert.equal(actionRequest(watch('expired'), 'resume'), null);
});

test('debug projects only code, safe error categories, workspace steps and web domains', async () => {
  const { callDetails } = await state();
  const code = 'await workspace("list_work", {})';
  const trace = { name: 'run_code', status: 'error', kind: 'refused', code, duration_ms: 15, error: 'private', reasoning: 'private',
    output: JSON.stringify({ result: 'private', debug: [{ operation: 'list_work', status: 'done', ms: 0, detail: 'One chat', source: 'Notes', sig: 'private' }] }) };
  const details = callDetails(trace);
  assert.equal(details.code, code);
  assert.equal(details.ms, 15);
  assert.equal(details.issue, 'Request refused');
  assert.deepEqual(details.steps, [{ name: 'list_work', status: 'done', ms: 0, source: 'Notes', detail: 'One chat' }]);
  assert.doesNotMatch(JSON.stringify(details), /private/);
  assert.doesNotMatch(callDetails({ ...trace, code: 'const token = "private"' }).code, /private/);
  const web = callDetails({ name: 'web_search', results: [{ url: 'https://docs.example.com/path?q=private', snippet: 'private' }] });
  assert.deepEqual(web.sources, ['docs.example.com']);
  assert.doesNotMatch(JSON.stringify(web), /private/);
});
