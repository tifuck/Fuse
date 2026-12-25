// Chat markdown parsing (static/chat/markdown.js): text to block and inline
// tokens, no markup. Themes draw the tokens.
const { test } = require('node:test');
const assert = require('node:assert/strict');

const md = () => import('../../static/chat/markdown.js');
const T = '```';
const kinds = (tokens) => tokens.map((t) => t.type);
// Inline nodes as a compact string: text as is, others as <t:...>.
const flat = (nodes) => nodes.map((n) => (n.t === 'text' ? n.v : n.t === 'code' ? `<code:${n.v}>` : n.t === 'br' ? '<br>'
  : n.t === 'link' ? `<link:${n.href}|${flat(n.c)}>` : n.t === 'autolink' ? `<auto:${n.href}>` : n.t === 'image' ? `<img:${n.href}|${n.alt}>`
    : `<${n.t}:${flat(n.c)}>`)).join('');

test('backticks inside a line never open a code block', async () => {
  const { parseBlocks, parseInline } = await md();
  const blocks = parseBlocks(`The box turns ${T} into code.\n\n- typing ${T} alone opens it\n- next`);
  assert.deepEqual(kinds(blocks), ['paragraph', 'list'], 'the rest of the message is not swallowed into code');
  assert.equal(flat(parseInline(blocks[0].text)), `The box turns ${T} into code.`);
  assert.equal(flat(parseInline(`Run ${T}npm test${T} now.`)), 'Run <code:npm test> now.', 'a one-line span loses nothing');
  assert.deepEqual(kinds(parseBlocks(`${T}npm test${T} at line start`)), ['paragraph']);
  // A sentence that starts with backticks is not a fence either.
  assert.deepEqual(kinds(parseBlocks(`${T} alone on a line opens a code box.\n\nMore text.`)), ['paragraph', 'paragraph']);
});

test('a fence opens whatever one word follows it: paths, lang:path, line citations', async () => {
  const { parseBlocks } = await md();
  // [info, language to highlight as, label shown]
  const cases = [
    ['3539:3541:/root/app/manager.py', 'py', '/root/app/manager.py:3539-3541'],
    ['7:7:src/a.ts', 'ts', 'src/a.ts:7'],
    ['python:src/a.py', 'python', 'src/a.py'],
    ['src/app/main.rs', 'rs', 'src/app/main.rs'],
    ['a.py', 'py', 'a.py'],
    ['docker/Dockerfile', 'dockerfile', 'docker/Dockerfile'],
    ['C:\\src\\a.cs', 'cs', 'C:\\src\\a.cs'],
    ['c++', 'c++', 'c++'],
    ['{.python}', '{.python}', '{.python}'],
    ['js:', 'js:', 'js:'],
    ['', '', ''],
  ];
  for (const [info, lang, label] of cases) {
    const blocks = parseBlocks('before\n\n' + T + info + '\ncode\n' + T + '\n\nafter');
    assert.deepEqual(kinds(blocks), ['paragraph', 'code', 'paragraph'], info);
    assert.deepEqual([blocks[1].lang, blocks[1].label, blocks[1].text], [lang, label, 'code'], info);
  }
  // A rejected opener made its close an opener: prose became code and code prose.
  const two = parseBlocks('a\n\n' + T + '1:2:/x.py\none\n' + T + '\n\nprose\n\n' + T + '3:4:/x.py\ntwo\n' + T + '\n\nend');
  assert.deepEqual(two.map((t) => t.type === 'code' ? t.text : t.type), ['paragraph', 'one', 'paragraph', 'two', 'paragraph']);
  assert.deepEqual(kinds(parseBlocks('~~~struck~~~ at line start\n\nmore')), ['paragraph', 'paragraph']);
});

test('a long info with a lone close below is a titled fence, not prose with the close as an opener', async () => {
  const { parseBlocks } = await md();
  const blocks = parseBlocks(`${T}🎁 Weekend Bonus: 100M GLM-5.4 Tokens on ZCode\nGet tokens!\n${T}\n\nCan you look?`);
  assert.deepEqual(blocks.map((t) => t.type === 'code' ? [t.label, t.lang, t.text] : t.type), [['🎁 Weekend Bonus: 100M GLM-5.4 Tokens on ZCode', '', 'Get tokens!'], 'paragraph']);
  // Fences below that pair up on their own keep the sentence a sentence.
  assert.deepEqual(kinds(parseBlocks(`${T} alone opens a box, like this:\n\n${T}\ncode\n${T}\n\nend`)), ['paragraph', 'code', 'paragraph']);
});

test('fences: languages, tildes, longer fences, quotes, list items, unclosed streams', async () => {
  const { parseBlocks } = await md();
  const [code] = parseBlocks(`${T}py title="a.py"\nx = 1\n${T}`);
  assert.deepEqual([code.type, code.lang, code.text, code.closed], ['code', 'py', 'x = 1', true]);
  assert.equal(parseBlocks('~~~\ntilde\n~~~')[0].text, 'tilde');
  assert.equal(parseBlocks(`\`\`\`\`md\n${T}js\nx\n${T}\n\`\`\`\``)[0].text, `${T}js\nx\n${T}`, 'a longer fence holds a shorter one');
  const [quote, after] = parseBlocks(`> ${T}\n> quoted\n> ${T}\n\nafter`);
  assert.deepEqual([quote.type, kinds(quote.children), quote.children[0].text, after.type], ['quote', ['code'], 'quoted', 'paragraph']);
  const [list] = parseBlocks(`1. Install:\n   ${T}bash\n   npm i\n   ${T}\n2. Run`);
  assert.deepEqual(list.items.map((item) => kinds(item.children)), [['paragraph', 'code'], ['paragraph']]);
  assert.equal(list.items[0].children[1].text, 'npm i');
  const open = parseBlocks(`Text\n${T}js\nconst a = 1;`).at(-1);
  assert.deepEqual([open.type, open.text, open.closed], ['code', 'const a = 1;', false], 'a streamed block shows before its close');
  const slip = parseBlocks(`Run this:${T}bash\nls\n${T}`);
  assert.deepEqual(kinds(slip), ['paragraph', 'code'], '"text```lang" with code below is a model slip, not prose');
});

test('fences keep literal tabs in code, including Makefile recipes', async () => {
  const { parseBlocks } = await md();
  const body = 'all:\n\t@echo done\n\t\tmore\n  \tmixed';
  const open = `${T}makefile\n${body}`;
  assert.equal(parseBlocks(open)[0].text, body);
  assert.equal(parseBlocks(`${open}\n${T}`)[0].text, body);
  assert.equal(parseBlocks(`${T}\n\t${T}\n${T}`)[0].text, `\t${T}`, 'a tab is too deep to close');
});

test('fences remove only structural indentation in tab-indented lists', async () => {
  const { parseBlocks } = await md();
  const [list] = parseBlocks('- Build:\n\t- Recipe:\n\t  ~~~make\n\t  all:\n\t  \t\n\t  \t@echo ok\n\t  ~~~\n- Next');
  assert.equal(list.items.length, 2);
  const nested = list.items[0].children[1];
  const code = nested.items[0].children[1];
  assert.deepEqual([code.type, code.closed, code.text], ['code', true, 'all:\n\t\n\t@echo ok']);
  assert.equal(parseBlocks(`\t${T}\n    \tcmd\n\t${T}`)[0].text, '\tcmd');
});

test('a fence line 4+ spaces deeper than the opener does not close it: a diff of a markdown file', async () => {
  const { parseBlocks } = await md();
  const diff = ['+1. Start:', '+   ' + T + 'bash', '+   git a', '+   ' + T, '    ' + T + 'bash', '    git b', '    ' + T, '+done'];
  const blocks = parseBlocks([T + 'diff', ...diff, T, '', 'Prose after.'].join('\n'));
  assert.deepEqual(kinds(blocks), ['code', 'paragraph']);
  assert.equal(blocks[0].text, diff.join('\n'));
  assert.deepEqual(kinds(parseBlocks(`1. Run:\n   ${T}bash\n   git a\n   ${T}\n\nAfter.`)), ['list', 'paragraph'], 'a fence in a list item still closes');
  assert.deepEqual(kinds(parseBlocks(`${T}\na\n   ${T}\nAfter.`)), ['code', 'paragraph'], 'up to 3 spaces deeper closes');
});

test('inline: code spans, escapes, emphasis, links, autolinks, breaks', async () => {
  const { parseInline } = await md();
  const f = (s) => flat(parseInline(s));
  assert.equal(f(`Write \`\` ${T} \`\` to fence, \`\`a \` b\`\` too`), `Write <code:${T}> to fence, <code:a \` b> too`);
  assert.equal(f('`unclosed and *em*'), '`unclosed and <em:em>');
  assert.equal(f('\\*not em\\* and \\`not code\\`'), '*not em* and `not code`');
  assert.equal(f('my_var_name and _em_ and **b _i_ b**'), 'my_var_name and <em:em> and <strong:b <em:i> b>');
  assert.equal(f('***both*** ~~gone~~ ~kept~'), '<em:<strong:both>> <del:gone> ~kept~');
  assert.equal(f('[docs](https://w.org/Foo_(bar)) end'), '<link:https://w.org/Foo_(bar)|docs> end');
  assert.equal(f('see https://x.io/a_b. or (https://x.io/c)'), 'see <auto:https://x.io/a_b>. or (<auto:https://x.io/c>)');
  assert.equal(f('![alt](https://x.io/a.png)'), '<img:https://x.io/a.png|alt>');
  assert.equal(f('one  \ntwo\\\nthree\nfour'), 'one<br>two<br>three<br>four');
  assert.equal(f('[*a*](https://x.io)'), '<link:https://x.io|<em:a>>');
});

test('lists keep their numbers, nest by indentation and carry task boxes', async () => {
  const { parseBlocks } = await md();
  const [ol] = parseBlocks('3. three\n4. four');
  assert.deepEqual([ol.ordered, ol.start, ol.items.length], [true, 3, 2]);
  const [nested] = parseBlocks('1. One\n  - sub a\n  - sub b\n2. Two');
  assert.deepEqual(kinds(nested.items[0].children), ['paragraph', 'list'], 'two spaces nest under a numbered item');
  const [tasks] = parseBlocks('- [x] done\n- [ ] open\n- plain');
  assert.deepEqual(tasks.items.map((item) => item.task), [true, false, null]);
  assert.equal(tasks.items[0].children[0].text, 'done');
  assert.deepEqual(kinds(parseBlocks('Text\n- list right after text')), ['paragraph', 'list']);
  assert.deepEqual(kinds(parseBlocks('Text\n2. not a list')), ['paragraph']);
  const [loose] = parseBlocks('- one\n\n  more of one\n\n- two');
  assert.deepEqual(loose.items.map((item) => kinds(item.children)), [['paragraph', 'paragraph'], ['paragraph']]);
});

test('tables, headings, rules and alerts', async () => {
  const { parseBlocks } = await md();
  const [table] = parseBlocks('| a | b | c |\n|:--|:-:|--:|\n| `x | y` | a \\| b | `p \\| q` |');
  assert.deepEqual([table.align, table.rows[0]], [['left', 'center', 'right'], ['`x | y`', 'a | b', '`p | q`']]);
  assert.deepEqual(kinds(parseBlocks('| a |\n| b |')), ['paragraph'], 'no separator row, no table');
  assert.deepEqual(parseBlocks('Title\n=====\n\nSub\n---').map((t) => [t.type, t.level, t.text]), [['heading', 1, 'Title'], ['heading', 2, 'Sub']]);
  assert.deepEqual(kinds(parseBlocks('***\n\n- - -')), ['hr', 'hr']);
  assert.deepEqual(kinds(parseBlocks('#NoSpace')), ['paragraph']);
  const [alert] = parseBlocks('> [!WARNING]\n> Careful:\n> - one');
  assert.deepEqual([alert.alert, kinds(alert.children)], ['warning', ['paragraph', 'list']]);
});

test('a stream can freeze every block before the boundary: split parses match the whole', async () => {
  const { parseBlocks, stableBoundary } = await md();
  const strip = (tokens) => JSON.stringify(tokens, (key, value) => (key === 'offset' ? undefined : value));
  const text = [`Intro with ${T} inline.`, '1. Install:\n\n   ```bash\n   npm i\n   ```\n\n2. Run', '> [!NOTE]\n> quoted `code`',
    '| a | b |\n|---|---|\n| 1 | 2 |', `${T}js\nconst x = 1;\n\nconst y = 2;\n${T}`, 'Title\n---', '- [x] done\n- [ ] open', 'Last paragraph.'].join('\n\n');
  for (let n = 1; n <= text.length; n += 1) {
    const prefix = text.slice(0, n);
    const at = stableBoundary(prefix).block;
    if (!at) continue;
    assert.equal(strip([...parseBlocks(prefix.slice(0, at)), ...parseBlocks(prefix.slice(at))]), strip(parseBlocks(prefix)), `prefix of ${n}`);
  }
});

test('the boundary read from an earlier one is the boundary of the whole text', async () => {
  const { stableBoundary } = await md();
  const texts = [
    [`Intro with ${T} inline.`, '1. Install:\n\n   ```bash\n   npm i\n   ```\n\n2. Run', '> [!NOTE]\n> quoted', '| a | b |\n|---|---|\n| 1 | 2 |',
      `${T}js\nconst x = 1;\n\nconst y = 2;\n${T}`, 'Title\n---', 'Last paragraph.', 'One more.'].join('\n\n'),
    // Fences that only count once their close arrives turn frozen paragraphs into code.
    `${T}python title="a.py"\nimport x\n\ndef f():\n    pass\n${T}\n\nAfter the block.\n\nMore prose.`,
    `Run this:${T}bash\nnpm i\n\nnpm test\n${T}\n\nThen done.\n\nMore.`,
  ];
  for (const text of texts) {
    let from = 0;
    for (let n = 1; n <= text.length; n += 1) {
      const prefix = text.slice(0, n);
      const whole = stableBoundary(prefix).block;
      const next = stableBoundary(prefix, from).block;
      // A line still being typed ("2" before "2." joins its list) can move the
      // whole-text boundary back before `from`; a stream freezes nothing then.
      if (whole >= from) assert.equal(next, whole, `prefix of ${n}: ${JSON.stringify(prefix.slice(-20))}`);
      from = Math.max(from, next);
    }
  }
});

test('the stable boundary is an offset into the text as given, CRLF included', async () => {
  const { parseBlocks, stableBoundary } = await md();
  const text = `Intro\r\n\r\n${T}js\r\nx = 1\r\n${T}\r\n\r\nSome prose`;
  const tail = text.slice(stableBoundary(text).block);
  assert.equal(tail, 'Some prose');
  assert.deepEqual(kinds(parseBlocks(tail)), ['paragraph'], 'prose after a fence is not drawn as code');
});

test('details: a closed block holds blocks of its own; tags in code or still open stay text', async () => {
  const { parseBlocks } = await md();
  const text = `Intro\r\n\r\n<details open><summary>Read *me*</summary>\r\n\r\n- a\r\n\r\n<details>\r\nDeep\r\n</details>\r\n</details>\r\n${T}\r\n<details>\r\n${T}\r\n\r\n<details><summary>Late</summary>\r\nnever closed`;
  const [intro, details, code, ...rest] = parseBlocks(text);
  assert.deepEqual([intro.type, details.type, details.open, details.summary, code.type, code.text], ['paragraph', 'details', true, 'Read *me*', 'code', '<details>']);
  assert.deepEqual(details.children.map((t) => t.type), ['list', 'details']);
  assert.deepEqual([details.children[1].summary, details.children[1].children[0].text], [null, 'Deep']);
  assert.equal(text.slice(details.offset, details.offset + 14), '<details open>', 'offsets read into the text as given');
  assert.equal(text.slice(details.children[1].offset, details.children[1].offset + 9), '<details>', 'a nested block has its offset too');
  assert.deepEqual(rest.map((t) => t.type), ['paragraph'], 'a block still waiting for its close is text');
  assert.equal(parseBlocks('<details><summary>A</summary>one line</details>')[0].children[0].text, 'one line');
});

test('details: inline code or prose that starts a line with backticks opens no fence before them', async () => {
  const { parseBlocks } = await md();
  const details = '<details><summary>Log</summary>\nok\n</details>';
  assert.deepEqual(kinds(parseBlocks(`${T}npm test${T} runs it.\n\n${details}`)), ['paragraph', 'details']);
  assert.deepEqual(kinds(parseBlocks(`${T} alone on a line opens a code box.\n\n${details}`)), ['paragraph', 'details']);
});

// A stream as markdown-stream.js drives it: whole lines, the cuts it got
// last time given back.
function streamCuts(stableBoundary, text, step = 1) {
  const cuts = [];
  let from = 0;
  let item = 0;
  for (let n = 1; n <= text.length; n += step) {
    const prefix = text.slice(0, n);
    const whole = prefix.slice(0, prefix.lastIndexOf('\n') + 1);
    const cut = stableBoundary(whole, from, item);
    // A fence that only counts once it closes turned frozen blocks into code:
    // the stream draws them again.
    if (cut.block < from) cuts.forEach((c) => { if (c.block > cut.block) c.until ??= whole; });
    from = cut.block;
    item = cut.item;
    cuts.push({ prefix: whole, ...cut });
  }
  return cuts;
}

const STREAMED = [
  ['Intro', '1. one `x`\n2. two\n   more of two\n3. three\n4. four', '- a\n- b\n  - nested\n- c', 'Middle.', '- [x] done\n\n- [ ] loose', 'End.'].join('\n\n'),
  '| a | b |\n|---|:-:|\n| 1 | **2** |\n| 3 | 4 |\n| 5 | 6 |\n\nAfter.\n\n| x |\n|---|\n| y |\n| z |',
  `<details><summary>Notes</summary>\n\nHidden.\n\n1. x\n2. y\n\n</details>\n\nMiddle para\n#tag line\n\n1. a\n2.5 is a number\n3. c\n\n<details open>\n<summary>Open</summary>\n\nInner\n\n<details><summary>Nested</summary>\nDeep\n</details>\n\n</details>\n\nTail\n\n<details><summary>Sources</summary>\n\n- one\n- two\n\n</details>`,
  `Run this:${T}bash\nnpm i\n\nnpm test\n${T}\n\n- a\n- b\n\n${T}python title="a.py"\nimport x\n\ndef f():\n    pass\n${T}\n\nMore.`,
];

test('a stream freezes on whole lines, and what it froze stays: blocks, list items, table rows, details', async () => {
  const { parseBlocks, stableBoundary } = await md();
  const strip = (tokens) => JSON.stringify(tokens, (key, value) => (key === 'offset' || key === 'start' || key === 'loose' ? undefined : value));
  const items = (token) => (token.type === 'list' ? token.items : token.rows);
  for (const text of STREAMED) {
    const cuts = streamCuts(stableBoundary, text);
    for (const { prefix, block, item, until } of cuts) {
      // Every later text, the whole one included, still splits there.
      for (const later of [prefix, until ? until.slice(0, until.lastIndexOf('\n', until.length - 2) + 1) : text]) {
        assert.equal(strip([...parseBlocks(later.slice(0, block)), ...parseBlocks(later.slice(block))]), strip(parseBlocks(later)), `block ${block} of ${JSON.stringify(prefix.slice(-30))}`);
        if (!item) continue;
        const [trailing] = parseBlocks(later.slice(block));
        const head = trailing.type === 'table' ? later.slice(block).split('\n').slice(0, 2).join('\n') + '\n' : '';
        const before = items(parseBlocks(later.slice(block, item))[0]);
        const after = items(parseBlocks(head + later.slice(item))[0]);
        assert.equal(strip(items(trailing)), strip([...before, ...after].slice(0, items(trailing).length)), `item ${item} of ${JSON.stringify(prefix.slice(-30))}`);
        assert.equal(strip(items(trailing).slice(0, before.length)), strip(before));
      }
    }
    // Not with a fence that only counts once it closes: it may swallow them.
    assert.equal(cuts.some((cut) => cut.item), text !== STREAMED[3], 'items were frozen');
  }
  // A line still being typed freezes nothing: "2." might be "2.5".
  assert.equal(stableBoundary('1. a\n').item, 0);
  assert.ok(stableBoundary('1. a\n2. b\n').item > 0);
});

test('the cuts read from earlier ones are those of the whole text', async () => {
  const { stableBoundary } = await md();
  for (const text of STREAMED) {
    for (const { prefix, block, item, code } of streamCuts(stableBoundary, text)) {
      const whole = stableBoundary(prefix.slice(0, prefix.lastIndexOf('\n') + 1));
      if (whole.block >= block) assert.deepEqual({ block, item, code }, whole, JSON.stringify(prefix.slice(-30)));
    }
  }
});

test('an open fence at the margin says where its body starts, as its lines only grow', async () => {
  const { stableBoundary } = await md();
  const text = `Para\n\n${T}js\nconst a = 1;\n`;
  assert.equal(stableBoundary(text).code, text.indexOf('const'));
  assert.equal(stableBoundary(`${text}${T}\n`).code, 0, 'closed');
  assert.equal(stableBoundary(`Para\n\n  ${T}js\nx\n`).code, 0, 'indented: its lines are cut by that indent');
  assert.equal(stableBoundary('- a\n\n  ```\n  x\n').code, 0, 'in a list item');
});

function theme(view, md, extra = {}) {
  const escapeHtml = (v) => String(v || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  return import(`../../static/themes/${view}/markdown-syntax.js`).then((m) => m.create({ detailProbe: false, escapeHtml, parseBlocks: md.parseBlocks, parseInline: md.parseInline, safeUrl: (u) => u, ...extra }));
}

test('a disclosure keeps its id however much of the message a render draws', async () => {
  const m = await md();
  globalThis.window = {};
  globalThis.document = { getElementById: () => null };
  const text = STREAMED[2];
  for (const view of ['console', 'tail', 'desktop']) {
    const { renderDetailsBlocks } = await theme(view, m);
    const full = renderDetailsBlocks(text, [], true, 0);
    assert.equal((full.match(/data-md-details="\d+"/g) || []).length, 4);
    for (const { block } of streamCuts(m.stableBoundary, text, 5)) {
      assert.equal(renderDetailsBlocks(text.slice(0, block), [], true, 0) + renderDetailsBlocks(text.slice(block), [], true, block), full, `split at ${block}`);
    }
  }
});

test('highlights: least recently used leave the cache first; a file body is highlighted once, then cut into lines', async () => {
  const m = await md();
  const calls = [];
  globalThis.window = { hljs: { getLanguage: () => true, highlight: (code) => { calls.push(code); return { value: `<b>${code}</b>` }; } } };
  for (const view of ['console', 'tail', 'desktop']) {
    const { highlightCode, _hljsCache, _HLJS_CACHE_MAX } = await theme(view, m);
    for (let i = 0; i < _HLJS_CACHE_MAX; i += 1) highlightCode('js', `x${i}`);
    highlightCode('js', 'x0');
    highlightCode('js', 'new');
    assert.equal(_hljsCache.size, _HLJS_CACHE_MAX);
    assert.ok(_hljsCache.has('js\u0000x0') && !_hljsCache.has('js\u0000x1'), 'x1 went, x0 was just used');
    calls.length = 0;
    highlightCode('js', 'x0');
    assert.equal(calls.length, 0, 'a hit');
    const comment = '<span class="hljs-comment">/* one\n\ntwo */</span>\n<span class="hljs-keyword">let</span> a;';
    const { consoleNumberedHtml } = (await import(`../../static/themes/${view}/tool-formatting.js`)).create({
      escapeHtml: String, highlightCode: (lang, code) => { calls.push(code); return comment; },
    });
    calls.length = 0;
    const html = consoleNumberedHtml('/* one\n\ntwo */\nlet a;', { lang: 'js' });
    assert.equal(calls.length, 1, 'one highlight for the body');
    assert.deepEqual([...html.matchAll(/class="chat-console-nbody">(.*?)<\/span><\/div>/g)].map((r) => r[1]),
      ['<span class="hljs-comment">/* one</span>', ' ', '<span class="hljs-comment">two */</span>', '<span class="hljs-keyword">let</span> a;']);
  }
});

test('the highlight worker answers with what highlight.js gives in the page, null when it throws', () => {
  const vm = require('node:vm');
  const fs = require('node:fs');
  const path = require('node:path');
  const root = path.join(__dirname, '../..');
  const hljsFile = path.join(root, 'static/vendor/highlight/highlight.min.js');
  const answers = [];
  const loaded = [];
  const context = vm.createContext({ postMessage: (data) => answers.push({ ...data }) });
  context.self = context;
  context.importScripts = (url) => {
    loaded.push(url);
    vm.runInContext(fs.readFileSync(hljsFile, 'utf8'), context);
  };
  vm.runInContext(fs.readFileSync(path.join(root, 'static/chat/highlight-worker.js'), 'utf8'), context);
  const send = (data) => context.onmessage({ data });
  send({ hljs: '/static/vendor/highlight/highlight.min.js?v=1' });
  assert.deepEqual(loaded, ['/static/vendor/highlight/highlight.min.js?v=1']);
  const page = vm.createContext({});
  vm.runInContext(fs.readFileSync(hljsFile, 'utf8'), page);
  const source = 'const a = `x\n${b}`; /* two\nlines */\nfunction f() { return "s"; }';
  send({ id: 7, language: 'javascript', source });
  send({ id: 8, language: 'no-such-language', source });
  assert.deepEqual(answers, [{ id: 7, html: page.hljs.highlight(source, { language: 'javascript', ignoreIllegals: true }).value }, { id: 8, html: null }]);
});

test('composer marks keep every character and style what the sent message renders', async () => {
  const { marksHtml } = await import('../../static/chat/composer/marks.js');
  const text = (html) => html.replace(/<[^>]+>/g, '').replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&');
  const spans = (html) => [...html.matchAll(/<span class="cm-(\w+)">([^<]*)/g)].map((m) => `${m[1]}:${m[2]}`);
  const { html, styled } = marksHtml('`test` test `two` and **bold** _em_ ~~gone~~ [docs](https://x.io)');
  assert.equal(styled, true);
  assert.deepEqual(spans(html).filter((s) => !s.startsWith('mark:')),
    ['code:test', 'code:two', 'strong:bold', 'em:em', 'del:gone', 'link:docs']);
  assert.equal(marksHtml('a ` b, \\*not\\*, snake_case_name').styled, false, 'nothing styled where the message has no markup');
  assert.equal(spans(marksHtml('**a\n\nb**').html).length, 0, 'markup never crosses a blank line');
  // The mirror must hold exactly the field's text, whatever it is.
  const pieces = ['`', '``', '*', '**', '_', '~~', '[', ']', '(', ')', '\\', '\n', '\n\n', ' ', 'ab', 'https://x.io/a_b', '<', '&'];
  let seed = 1;
  const pick = () => { seed = (seed * 1103515245 + 12345) & 0x7fffffff; return pieces[seed % pieces.length]; };
  for (let n = 0; n < 3000; n += 1) {
    const input = Array.from({ length: 1 + (n % 24) }, pick).join('');
    const issues = input.length > 3 ? [{ start: 1, end: 3 }] : [];
    assert.equal(text(marksHtml(input, issues).html), input, JSON.stringify(input));
  }
});

test('a link asks first only when its text names another site than it opens', async () => {
  const { linkMisleads } = await md();
  assert.equal(linkMisleads('https://github.com/x', 'https://evil.example/'), true);
  assert.equal(linkMisleads('github.com', 'https://evil.example/github.com'), true);
  assert.equal(linkMisleads('https://github.com/x', 'https://github.com/y'), false);
  assert.equal(linkMisleads('github.com', 'https://www.github.com/x'), false, 'www. is the same site');
  assert.equal(linkMisleads('the docs', 'https://evil.example/'), false, 'plain words claim no site');
  assert.equal(linkMisleads('README.md', 'https://github.com/x/README.md'), false, 'a file name is no host');
});
