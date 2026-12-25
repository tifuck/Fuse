// Markdown parsing for chat: text in, tokens out. No DOM and no markup; each
// theme draws the tokens (static/themes/<t>/markdown-syntax.js).
//
// A CommonMark / GitHub subset tuned for model output. Blocks: fenced code
// (backticks or tildes), ATX and setext headings, rules, quotes (with GitHub
// alerts), lists (nested, task items), tables and paragraphs. Inline: escapes,
// code spans, emphasis, strikethrough, links, images, autolinks, line breaks.
// Every newline inside a paragraph is a line break, as chat expects. Raw HTML
// stays text, except block-position <details> (with an optional <summary>),
// and indented code blocks are not a thing: indentation only nests lists.

const ALERTS = ["note", "tip", "important", "warning", "caution"];

// Count tabs as four columns for block structure, but keep them in code.
const indentWidth = (lead) => lead.replace(/\t/g, "    ").length;
const indentOf = (line) => indentWidth(line.match(/^\s*/)[0]);
const isBlank = (line) => !line.trim();

function dedent(line, n) {
  let i = 0;
  while (n > 0 && i < line.length && /\s/.test(line[i])) {
    n -= line[i] === "\t" ? 4 : 1;
    i += 1;
  }
  // Only a tab split by the indentation boundary becomes spaces.
  return n < 0 ? " ".repeat(-n) + line.slice(i) : line.slice(i);
}

function fenceOpen(line) {
  const m = line.match(/^(\s*)(`{3,}|~{3,})(.*)$/);
  if (!m || (m[2][0] === "`" && m[3].includes("`"))) return null;
  return { indent: indentWidth(m[1]), ch: m[2][0], n: m[2].length, info: m[3].trim() };
}

function isFenceClose(line, fence) {
  // As in CommonMark, a close sits at most 3 spaces deeper than its opener:
  // a diff's context line of a fence nested in a list does not end the diff.
  const m = line.match(/^(\s*)(`{3,}|~{3,})\s*$/);
  return Boolean(m && m[2][0] === fence.ch && m[2].length >= fence.n && indentWidth(m[1]) <= fence.indent + 3);
}

function findClose(lines, from, fence) {
  for (let j = from; j < lines.length; j += 1) if (isFenceClose(lines[j], fence)) return j;
  return -1;
}

function headingOf(line) {
  const m = line.match(/^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$/);
  if (!m) return null;
  const text = (m[2] || "").replace(/(?:^|[ \t]+)#+$/, "").trim();
  return { level: m[1].length, text };
}

const isRule = (line) => /^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$/.test(line);
const isQuote = (line) => /^ {0,3}>/.test(line);

function listMarker(line) {
  const m = line.match(/^(\s*)([-*+]|\d{1,9}[.)])(?:([ \t]+)(.*)|[ \t]*)$/);
  if (!m) return null;
  const indent = indentWidth(m[1]);
  const ordered = /\d/.test(m[2]);
  const gap = m[3] ? Math.min(m[3].length, 4) : 1;
  return {
    indent,
    ordered,
    bullet: ordered ? m[2].slice(-1) : m[2],
    number: ordered ? parseInt(m[2], 10) : 0,
    content: indent + m[2].length + gap,
    text: m[3] && m[3].length > 4 ? " ".repeat(m[3].length - 1) + m[4] : (m[4] || ""),
  };
}

const TABLE_SEP = /^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$/;

// Cells of a table row: pipes split, except escaped ones and those inside code.
export function splitRow(line) {
  let s = line.trim();
  if (s.startsWith("|")) s = s.slice(1);
  if (s.endsWith("|") && !s.endsWith("\\|")) s = s.slice(0, -1);
  const cells = [];
  let cell = "";
  for (let i = 0; i < s.length; i += 1) {
    const ch = s[i];
    if (ch === "\\" && s[i + 1] === "|") {
      cell += "|";
      i += 1;
    } else if (ch === "`") {
      const run = s.slice(i).match(/^`+/)[0];
      const close = s.indexOf(run, i + run.length);
      if (close < 0) {
        cell += run;
        i += run.length - 1;
      } else {
        // GitHub unescapes \| inside a cell's code too.
        cell += s.slice(i, close + run.length).replace(/\\\|/g, "|");
        i = close + run.length - 1;
      }
    } else if (ch === "|") {
      cells.push(cell.trim());
      cell = "";
    } else cell += ch;
  }
  cells.push(cell.trim());
  return cells;
}

function tableAt(lines, i) {
  const head = lines[i];
  const sep = lines[i + 1];
  if (sep === undefined || !head.includes("|") || !TABLE_SEP.test(sep)) return false;
  return splitRow(sep).length === splitRow(head).length;
}

// Does this line open a block that ends a paragraph?
function interrupts(lines, i) {
  const line = lines[i];
  if (headingOf(line) || isRule(line) || isQuote(line) || tableAt(lines, i)) return true;
  if (fenceStart(lines, i)) return true;
  const marker = listMarker(line);
  return Boolean(marker && marker.text.trim() && (!marker.ordered || marker.number === 1));
}

// The fence opened on line i, or null. A bare opener or one followed by a
// single word always opens (a streamed block has no close yet), whatever the
// word's punctuation: a language, a path, "python:src/a.py", a citation like
// "12:14:src/a.py". Rejecting one turns its close into an opener, and every
// fence after it inside out. Longer info ("``` like this" in prose) needs a
// close below and must read like attributes, so a sentence that starts with
// backticks stays a sentence.
function fenceStart(lines, i) {
  const fence = fenceOpen(lines[i]);
  if (!fence) return null;
  const words = fence.info.split(/\s+/).filter(Boolean);
  if (words.some((word) => word.includes(fence.ch))) return null; // "~~~struck~~~"
  if (words.length <= 1) return fence;
  if (findClose(lines, i + 1, fence) < 0) return null;
  if (words.length <= 3 || /[={]/.test(fence.info)) return fence;
  // Unless the fences below pair up without it: rejecting it would make its
  // close an opener nothing closes. Then the info is a title ("```🎁 Bonus: ...").
  const below = lines.slice(i + 1).filter((line) => fenceOpen(line)?.ch === fence.ch).length;
  return below % 2 ? { ...fence, title: true } : null;
}

// What a fence's first word names: the language to highlight as and the
// label to show. A language is both. A file ("src/a.py", "python:src/a.py")
// or lines of one ("12:14:src/a.py") is labelled by its path, and highlighted
// by its extension when no language is given.
function fenceNames(word) {
  const cite = word.match(/^(\d+):(\d+):(.+)$/);
  const named = !cite && word.match(/^([\w+#-]{2,}):(.+)$/);
  const path = cite ? cite[3] : named ? named[2] : /[\\/]|[^.]\.\w+$/.test(word) ? word : "";
  if (!path) return { lang: word, label: word };
  const name = path.split(/[\\/]/).pop();
  const lang = named ? named[1] : (name.match(/\.(\w+)$/) || ["", name])[1].toLowerCase();
  return { lang, label: cite ? `${path}:${cite[1]}${cite[2] === cite[1] ? "" : `-${cite[2]}`}` : path };
}

function readFence(lines, i, fence) {
  const close = findClose(lines, i + 1, fence);
  const end = close < 0 ? lines.length : close;
  const body = lines.slice(i + 1, end).map((line) => dedent(line, fence.indent));
  const names = fence.title ? { lang: "", label: fence.info } : fenceNames(fence.info.split(/\s+/)[0] || "");
  return { token: { type: "code", ...names, info: fence.info, text: body.join("\n"), closed: close >= 0 }, next: end + (close < 0 ? 0 : 1) };
}

function readList(lines, i, offsets) {
  const first = listMarker(lines[i]);
  const reach = (marker) => Math.min(marker.content, marker.indent + 2);
  const sibling = (marker) => marker && marker.ordered === first.ordered && marker.bullet === first.bullet && marker.indent < reach(first);
  const items = [];
  let loose = false;
  while (i < lines.length) {
    const marker = listMarker(lines[i]);
    if (!sibling(marker)) break;
    const start = i;
    const keep = reach(marker);
    const body = [marker.text];
    let lazy = Boolean(marker.text.trim());
    i += 1;
    while (i < lines.length) {
      const line = lines[i];
      if (isBlank(line)) {
        let j = i;
        while (j < lines.length && isBlank(lines[j])) j += 1;
        if (j < lines.length && indentOf(lines[j]) >= keep) {
          body.push(...lines.slice(i, j).map((line) => dedent(line, marker.content)));
          i = j;
          lazy = false;
          continue;
        }
        if (j < lines.length && sibling(listMarker(lines[j]))) loose = true;
        break;
      }
      if (indentOf(line) >= keep) {
        body.push(dedent(line, marker.content));
        lazy = !fenceOpen(line);
        i += 1;
        continue;
      }
      if (lazy && !interrupts(lines, i) && !listMarker(line)) {
        body.push(line.trim());
        i += 1;
        continue;
      }
      break;
    }
    const task = body[0].match(/^\[([ xX])\][ \t]+/);
    if (task) body[0] = body[0].slice(task[0].length);
    const entry = { task: task ? task[1] !== " " : null, children: parseLines(body) };
    if (offsets) entry.offset = offsets[start];
    items.push(entry);
    if (i < lines.length && isBlank(lines[i])) {
      let j = i;
      while (j < lines.length && isBlank(lines[j])) j += 1;
      if (j < lines.length && sibling(listMarker(lines[j]))) {
        loose = true;
        i = j;
      } else break;
    }
  }
  return { token: { type: "list", ordered: first.ordered, start: first.number, loose, items }, next: i };
}

function readTable(lines, i) {
  const align = splitRow(lines[i + 1]).map((cell) => {
    const left = cell.startsWith(":");
    const right = cell.endsWith(":");
    return left && right ? "center" : right ? "right" : left ? "left" : "";
  });
  const head = splitRow(lines[i]);
  const rows = [];
  let j = i + 2;
  while (j < lines.length && !isBlank(lines[j]) && lines[j].includes("|") && !fenceOpen(lines[j]) && !isQuote(lines[j]) && !headingOf(lines[j])) {
    rows.push(splitRow(lines[j]));
    j += 1;
  }
  return { token: { type: "table", align, head, rows }, next: j };
}

function readQuote(lines, i) {
  const inner = [];
  while (i < lines.length && isQuote(lines[i])) {
    inner.push(lines[i].replace(/^ {0,3}> ?/, ""));
    i += 1;
  }
  let alert = "";
  const m = (inner[0] || "").match(/^\s*\[!(\w+)\]\s*(.*)$/);
  if (m && ALERTS.includes(m[1].toLowerCase())) {
    alert = m[1].toLowerCase();
    inner[0] = m[2];
  }
  return { token: { type: "quote", alert, children: parseLines(inner) }, next: i };
}

// One block from line i: { token, next } (token null for a skipped line).
function readBlock(lines, i, offsets) {
  const line = lines[i];
  if (isBlank(line)) return { token: null, next: i + 1 };
  const fence = fenceStart(lines, i);
  if (fence) {
    // A fence "named" like a heading wraps markdown, not code.
    if (fence.info.startsWith("#")) {
      const close = findClose(lines, i + 1, fence);
      const end = close < 0 ? lines.length : close;
      return { tokens: parseLines([fence.info, ...lines.slice(i + 1, end)]), next: end + (close < 0 ? 0 : 1) };
    }
    return readFence(lines, i, fence);
  }
  const heading = headingOf(line);
  if (heading) return { token: { type: "heading", ...heading }, next: i + 1 };
  if (isRule(line)) return { token: { type: "hr" }, next: i + 1 };
  if (isQuote(line)) return readQuote(lines, i);
  if (listMarker(line)) return readList(lines, i, offsets);
  if (tableAt(lines, i)) return readTable(lines, i);
  return readParagraph(lines, i);
}

function readParagraph(lines, i) {
  const text = [];
  let j = i;
  while (j < lines.length && !isBlank(lines[j])) {
    if (text.length) {
      const setext = lines[j].match(/^ {0,3}(=+|-+)[ \t]*$/);
      if (setext) return { token: { type: "heading", level: setext[1][0] === "=" ? 1 : 2, text: text.map((line) => line.trim()).join("\n") }, next: j + 1 };
      if (interrupts(lines, j)) break;
    }
    // A model's "Run this:```bash" with the code on the very next lines.
    const slip = lines[j].match(/^(.*\S)[ \t]*(`{3,}|~{3,})([\w+#.-]*)[ \t]*$/);
    if (slip && !slip[1].includes(slip[2]) && j + 1 < lines.length && !isBlank(lines[j + 1])) {
      const fence = { indent: 0, ch: slip[2][0], n: slip[2].length, info: slip[3] };
      if (findClose(lines, j + 1, fence) >= 0) {
        text.push(slip[1]);
        const code = readFence(lines, j, fence);
        return { tokens: [{ type: "paragraph", text: text.join("\n") }, code.token], next: code.next };
      }
    }
    text.push(lines[j]);
    j += 1;
  }
  return { token: { type: "paragraph", text: text.map((line) => line.trimStart()).join("\n") }, next: j };
}

function parseLines(lines, offsets) {
  const out = [];
  let i = 0;
  while (i < lines.length) {
    const { token, tokens, next } = readBlock(lines, i, offsets);
    const add = tokens || (token ? [token] : []);
    if (offsets) add.forEach((t) => { t.offset = offsets[i]; });
    out.push(...add);
    i = Math.max(next, i + 1);
  }
  return out;
}

function splitLines(src) {
  const text = String(src || "");
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  const offsets = [0];
  for (const m of text.matchAll(/\r\n?|\n/g)) offsets.push(m.index + m[0].length);
  return { text, lines, offsets };
}

// Where the line at `at` ends: [its end, where the next line starts].
function lineEnd(text, at) {
  const re = /\r\n?|\n/g;
  re.lastIndex = at;
  const m = re.exec(text);
  return m ? [m.index, m.index + m[0].length] : [text.length, text.length];
}

const lineAt = (text, at) => text.slice(at, lineEnd(text, at)[0]);

// <details> blocks, found on the raw lines before markdown is read: a line
// that opens one (`<details>` or `<details open>`, then <summary> or
// nothing) and a closing tag at the end of that line or alone on a later
// one. Tags in fenced code, inline code and prose never pair up. A node has
// the line it opens on, the column its body starts at, `end` ([line, column]
// of its closing tag, none while it is still open) and its children.
function detailsTree(lines) {
  const roots = [];
  const stack = [];
  let fence = null;
  lines.forEach((line, n) => {
    if (fence) {
      if (isFenceClose(line, fence)) fence = null;
      return;
    }
    // A fence as the blocks read one (fenceStart): ```code``` at a line's
    // start is inline code, not one.
    fence = fenceStart(lines, n);
    if (fence) return;
    const opening = line.match(/^ {0,3}<details(\s+open)?\s*>(?=\s*(?:<summary>|$))/i);
    if (opening && stack.length < 32) {
      const node = { line: n, col: opening[0].length, open: Boolean(opening[1]), children: [] };
      (stack.length ? stack[stack.length - 1].children : roots).push(node);
      stack.push(node);
    }
    // A close may follow an inline summary/body, but never a backtick
    // example or a tag mentioned in ordinary prose.
    const close = line.match(/<\/details>\s*$/i);
    if (close && stack.length && (opening || /^ {0,3}<\/details>\s*$/i.test(line))) stack.pop().end = [n, close.index];
  });
  return roots;
}

// The lines between two [line, column] places.
function linesBetween(lines, [l0, c0], [l1, c1]) {
  const out = lines.slice(l0, l1 + 1);
  out[out.length - 1] = out[out.length - 1].slice(0, c1);
  out[0] = out[0].slice(c0);
  return out;
}

// Blocks of lines that hold <details>: the markdown around each closed one,
// which is a "details" token (its summary text and its own blocks). Those
// carry `offset` at any depth, other tokens on the top level only.
function parseDetails(lines, offsets, nodes, from, to, top) {
  const out = [];
  const plain = (a, b) => out.push(...parseLines(linesBetween(lines, a, b), top ? offsets.slice(a[0], b[0] + 1) : undefined));
  let at = from;
  for (const node of nodes) {
    if (!node.end) continue; // Still open: its lines stay text.
    plain(at, [node.line, 0]);
    const inner = linesBetween(lines, [node.line, node.col], node.end).join("\n");
    const summary = inner.match(/^\s*<summary>([^\n]*?)<\/summary>[ \t]*\n?/i);
    const skip = summary ? summary[0] : "";
    const breaks = skip.split("\n").length - 1;
    const body = breaks ? [node.line + breaks, skip.length - skip.lastIndexOf("\n") - 1] : [node.line, node.col + skip.length];
    out.push({ type: "details", open: node.open, summary: summary ? summary[1].trim() : null,
      children: parseDetails(lines, offsets, node.children, body, node.end, false), offset: offsets[node.line] });
    at = [node.end[0], node.end[1] + "</details>".length];
  }
  plain(at, to);
  return out;
}

// Block tokens for a message; top-level tokens carry `offset`, where the
// line they begin on starts in `src` (line endings as given), and so do the
// items of a top-level list and every details token.
export function parseBlocks(src) {
  const { text, lines, offsets } = splitLines(src);
  if (!/<details/i.test(text)) return parseLines(lines, offsets);
  return parseDetails(lines, offsets, detailsTree(lines), [0, 0], [lines.length - 1, Infinity], true);
}

// A fence that only counts once its close arrives: a title after the language
// or an opener at the end of a line of prose (fenceStart, readParagraph). It
// turns paragraphs already read into code, so nothing before it is final.
const LATE_FENCE = /[^\s`~][ \t]*(?:`{3,}|~{3,})|(?:`{3,}|~{3,})[ \t]*[^\s`~]\S*[ \t]+\S/;

// Where a stream can freeze what it drew (static/themes/<t>/markdown-stream.js).
// It passes whole lines only: a line still being typed can change what the
// lines before it are ("#" is a heading, "#tag" is not).
// - block: where the last top-level block starts. Every block before it is
//   final. `from` while there is one block after `from`.
// - item: where the last item of that block starts when it is a list (its
//   last row when a table) with items before it, which are final too; else 0.
// - code: where the body of that block starts when it is a fence still open
//   at the margin, else 0. Until it closes, its lines only grow.
// `from` and `item`: cuts an earlier call gave for the start of this text.
// Blocks parse the same from there, so a long message is not read again from
// its first line on every streamed frame.
export function stableBoundary(src, from = 0, item = 0) {
  const text = String(src || "");
  const late = LATE_FENCE.test(text);
  if (late) from = item = 0;
  // A closed <details> is one block. One still open stays text, and nothing
  // from the block its first line falls in is final: it all folds into the
  // details once the close comes.
  let start = from;
  let stop = text.length;
  let root = -1;
  let open = false;
  if (/<details/i.test(text)) {
    const { lines, offsets } = splitLines(text);
    for (const node of detailsTree(lines)) {
      if (!node.end) {
        stop = offsets[node.line];
        open = true;
        break;
      }
      const end = offsets[node.end[0]] + node.end[1] + "</details>".length;
      if (end > start) {
        start = end;
        root = offsets[node.line];
      }
    }
  }
  // The trailing block goes on from its last item: the items before it are
  // final, so it is read from there. A table's rows read under its head.
  const resume = item > start && item < stop;
  let top = start;
  while (resume && top < stop && !lineAt(text, top).trim()) top = lineEnd(text, top)[1];
  const head = resume && !listMarker(lineAt(text, top)) ? text.slice(top, lineEnd(text, lineEnd(text, top)[1])[1]) : "";
  const at = resume ? item : start;
  const { lines, offsets } = splitLines(head + text.slice(at, stop));
  const tokens = parseLines(lines, offsets);
  if (resume && tokens[0]?.type !== (head ? "table" : "list")) return stableBoundary(text, from);
  const shift = at - head.length;
  const last = tokens[tokens.length - 1];
  let block = from;
  if (tokens.length > 1 || (last && !resume && (open || start > from))) block = shift + last.offset;
  else if (!last) block = open ? stop : Math.max(root, from);
  const begins = resume && tokens.length === 1 ? top : shift + (last?.offset || 0);
  let cut = 0;
  if (!late && last?.type === "list" && last.items.length > 1) {
    const next = shift + last.items[last.items.length - 1].offset;
    const line = lineAt(text, next);
    // Read from one of its items, a list takes siblings at that item's indent.
    if (indentOf(line) === indentOf(lineAt(text, begins)) && !isRule(line)) cut = next;
  } else if (!late && last?.type === "table" && last.rows.length > 1) {
    // A row is a line, and the table is the last block: its last row is the
    // last line that is not blank.
    let end = stop;
    while (end > 0 && /\s/.test(text[end - 1])) end -= 1;
    cut = Math.max(text.lastIndexOf("\n", end - 1), text.lastIndexOf("\r", end - 1)) + 1;
  }
  if (!cut && resume && tokens.length === 1) cut = item;
  const code = !open && last?.type === "code" && !last.closed && /[`~]/.test(text[begins] || "") ? lineEnd(text, begins)[1] : 0;
  return { block, item: cut, code };
}

// ---- Inline ----

const PUNCT = /[\p{P}\p{S}]/u;
const SPACE = /\s/;
const ESCAPABLE = /[!-/:-@[-`{-~]/;

function flanking(src, at, len) {
  const before = at > 0 ? src[at - 1] : " ";
  const after = at + len < src.length ? src[at + len] : " ";
  const left = !SPACE.test(after) && (!PUNCT.test(after) || SPACE.test(before) || PUNCT.test(before));
  const right = !SPACE.test(before) && (!PUNCT.test(before) || SPACE.test(after) || PUNCT.test(after));
  return { left, right, before, after };
}

// The run of backticks at `at` closes where the next run of exactly its
// length starts (-1: never). `misses` remembers, per length, the offset from
// which no closing run exists, so unmatched backticks stay linear.
function codeClose(src, at, run, misses) {
  const from = at + run.length;
  if (from >= (misses.get(run.length) ?? Infinity)) return -1;
  let close = src.indexOf(run, from);
  while (close >= 0 && (src[close + run.length] === "`" || src[close - 1] === "`")) {
    close = src.indexOf(run, close + src.slice(close).match(/^`+/)[0].length);
  }
  if (close < 0) misses.set(run.length, Math.min(from, misses.get(run.length) ?? Infinity));
  return close;
}

// Each "[" that has a matching "]" (escapes and code spans skipped), found
// in one pass.
function bracketPairs(src, misses) {
  const pairs = new Map();
  const open = [];
  for (let i = 0; i < src.length; i += 1) {
    const ch = src[i];
    if (ch === "\\") i += 1;
    else if (ch === "`") {
      const run = src.slice(i).match(/^`+/)[0];
      const close = codeClose(src, i, run, misses);
      i = (close < 0 ? i : close) + run.length - 1;
    } else if (ch === "[") open.push(i);
    else if (ch === "]" && open.length) pairs.set(open.pop(), i);
  }
  return pairs;
}

// [label](dest "title") from `at` (the "["): { label, href, end } or null.
function linkAt(src, at, pairs) {
  const i = pairs.get(at);
  if (i === undefined || src[i + 1] !== "(") return null;
  const label = src.slice(at + 1, i);
  let j = i + 2;
  while (src[j] === " ") j += 1;
  let href = "";
  if (src[j] === "<") {
    const close = src.indexOf(">", j);
    if (close < 0 || src.slice(j, close).includes("\n")) return null;
    href = src.slice(j + 1, close);
    j = close + 1;
  } else {
    let parens = 0;
    const from = j;
    for (; j < src.length; j += 1) {
      const ch = src[j];
      if (ch === "\\" && j + 1 < src.length) { j += 1; continue; }
      if (/\s/.test(ch)) break;
      if (ch === "(") parens += 1;
      else if (ch === ")") {
        if (!parens) break;
        parens -= 1;
      }
    }
    href = src.slice(from, j).replace(/\\([!-/:-@[-`{-~])/g, "$1");
  }
  while (src[j] === " ") j += 1;
  const title = src.slice(j).match(/^("[^"\n]*"|'[^'\n]*'|\([^)\n]*\))\s*/);
  if (title) j += title[0].length;
  if (src[j] !== ")") return null;
  return { label, href, close: i, end: j + 1 };
}

// A bare URL from `at`: { href, end } or null. Trailing punctuation and an
// unbalanced closing parenthesis stay outside the link.
function bareUrlAt(src, at) {
  const before = at > 0 ? src[at - 1] : " ";
  if (!/[\s(*_~"'[]/.test(before)) return null;
  const m = src.slice(at).match(/^(?:https?:\/\/|mailto:)[^\s<>`]+/i);
  if (!m) return null;
  let href = m[0];
  for (;;) {
    if (/[.,;:!?'"*_~]$/.test(href)) href = href.slice(0, -1);
    else if (href.endsWith(")") && (href.match(/\(/g) || []).length < (href.match(/\)/g) || []).length) href = href.slice(0, -1);
    else break;
  }
  return /^(?:https?:\/\/|mailto:)./i.test(href) ? { href, end: at + href.length } : null;
}

// Whether a link's text names another site than its href opens: the text
// reads as a URL or bare host (`https://github.com/x`, `github.com`) whose
// host differs. Hosts compare without "www.".
export function linkMisleads(label, href) {
  const m = String(label || "").trim().match(/^(?:https?:\/\/)?((?:[a-z0-9-]+\.)+[a-z]{2,})\.?(?::\d+)?(?:[/?#]\S*)?$/i);
  if (!m) return false;
  // A bare file name (`README.md`, `main.py`) reads like a host; only a
  // scheme makes those count.
  if (!/^https?:\/\//i.test(String(label).trim()) && /\.(?:md|py|js|ts|json|sh|txt|html|css|go|rs|c|h|yml|yaml|toml|lock|log|sql|zip)$/i.test(m[1])) return false;
  let host;
  try { host = new URL(href).hostname; } catch (_) { return false; }
  const bare = (h) => h.toLowerCase().replace(/^www\./, "");
  return bare(m[1]) !== bare(host);
}

function pushText(items, text, s, e) {
  const last = items[items.length - 1];
  if (last && last.t === "text") {
    last.v += text;
    last.e = e;
  } else items.push({ t: "text", v: text, s, e });
}

// Inline nodes for a span of text: { t: "text" | "code" | "br" | "em" |
// "strong" | "del" | "link" | "image" | "autolink", ... }. Every node holds
// its source range [s, e); code, emphasis and links also the range of what
// sits between their markers [cs, ce). `base` offsets them (link labels).
export function parseInline(text, inLink = false, base = 0) {
  const src = String(text || "");
  const items = [];
  const misses = new Map();
  let pairs = null;
  const linkFrom = (at) => linkAt(src, at, pairs || (pairs = bracketPairs(src, misses)));
  let i = 0;
  while (i < src.length) {
    const ch = src[i];
    if (ch === "\\" && i + 1 < src.length && ESCAPABLE.test(src[i + 1])) {
      pushText(items, src[i + 1], base + i, base + i + 2);
      i += 2;
      continue;
    }
    if (ch === "\\" && src[i + 1] === "\n") {
      items.push({ t: "br", s: base + i, e: base + i + 2 });
      i += 2;
      continue;
    }
    if (ch === "\n") {
      const last = items[items.length - 1];
      if (last && last.t === "text") last.v = last.v.replace(/ +$/, "");
      const from = i;
      i += 1;
      while (src[i] === " ") i += 1;
      items.push({ t: "br", s: base + from, e: base + i });
      continue;
    }
    if (ch === "`") {
      const run = src.slice(i).match(/^`+/)[0];
      const close = codeClose(src, i, run, misses);
      if (close < 0) {
        pushText(items, run, base + i, base + i + run.length);
        i += run.length;
        continue;
      }
      let code = src.slice(i + run.length, close).replace(/\n/g, " ");
      if (/^ .*[^ ].* $/s.test(code) || /^ [^ ] $/.test(code)) code = code.slice(1, -1);
      items.push({ t: "code", v: code, s: base + i, e: base + close + run.length, cs: base + i + run.length, ce: base + close });
      i = close + run.length;
      continue;
    }
    if (ch === "!" && src[i + 1] === "[") {
      const link = linkFrom(i + 1);
      if (link) {
        items.push({ t: "image", href: link.href, alt: link.label, s: base + i, e: base + link.end, cs: base + i + 2, ce: base + link.close });
        i = link.end;
        continue;
      }
    }
    if (ch === "[" && !inLink) {
      const link = linkFrom(i);
      if (link) {
        items.push({ t: "link", href: link.href, c: parseInline(link.label, true, base + i + 1), s: base + i, e: base + link.end, cs: base + i + 1, ce: base + link.close });
        i = link.end;
        continue;
      }
    }
    if (ch === "<") {
      const m = src.slice(i).match(/^<((?:https?:\/\/|mailto:)[^\s<>]+)>/i);
      if (m && !inLink) {
        items.push({ t: "autolink", href: m[1], label: m[1], s: base + i, e: base + i + m[0].length, cs: base + i + 1, ce: base + i + m[0].length - 1 });
        i += m[0].length;
        continue;
      }
    }
    if ((ch === "h" || ch === "H" || ch === "m" || ch === "M") && !inLink) {
      const url = bareUrlAt(src, i);
      if (url) {
        items.push({ t: "autolink", href: url.href, label: url.href, s: base + i, e: base + url.end, cs: base + i, ce: base + url.end });
        i = url.end;
        continue;
      }
    }
    if (ch === "*" || ch === "_" || ch === "~") {
      const run = src.slice(i).match(ch === "*" ? /^\*+/ : ch === "_" ? /^_+/ : /^~+/)[0];
      if (ch === "~" && run.length !== 2) {
        pushText(items, run, base + i, base + i + run.length);
        i += run.length;
        continue;
      }
      const f = flanking(src, i, run.length);
      let open = f.left;
      let close = f.right;
      if (ch === "_") {
        open = f.left && (!f.right || PUNCT.test(f.before));
        close = f.right && (!f.left || PUNCT.test(f.after));
      }
      items.push({ t: "delim", ch, n: run.length, size: run.length, open, close, at: base + i });
      i += run.length;
      continue;
    }
    let j = i + 1;
    while (j < src.length && !/[\\\n`![<*_~hHmM]/.test(src[j])) j += 1;
    pushText(items, src.slice(i, j), base + i, base + j);
    i = j;
  }
  return finish(emphasis(items));
}

// CommonMark's delimiter matching: each closer takes the nearest opener of
// its kind; *, ** and *** (and _) nest, ~~ strikes.
function emphasis(items) {
  if (items.filter((item) => item.t === "delim").length > 500) return items;
  for (let c = 0; c < items.length; c += 1) {
    const closer = items[c];
    if (closer.t !== "delim" || !closer.close || !closer.n) continue;
    for (let o = c - 1; o >= 0; o -= 1) {
      const opener = items[o];
      if (opener.t !== "delim" || opener.ch !== closer.ch || !opener.open || !opener.n) continue;
      if (closer.ch !== "~" && (opener.close || closer.open) && (opener.size + closer.size) % 3 === 0 &&
          !(opener.size % 3 === 0 && closer.size % 3 === 0)) continue;
      const use = closer.ch === "~" ? 2 : opener.n >= 2 && closer.n >= 2 ? 2 : 1;
      const inner = finish(items.splice(o + 1, c - o - 1));
      // The opener gives up its last characters, the closer its first.
      const s = opener.at + opener.n - use;
      items.splice(o + 1, 0, { t: closer.ch === "~" ? "del" : use === 2 ? "strong" : "em", c: inner, s, e: closer.at + use, cs: s + use, ce: closer.at });
      opener.n -= use;
      closer.n -= use;
      closer.at += use;
      c = o + 1;
      break;
    }
  }
  return items;
}

function finish(items) {
  const out = [];
  for (const item of items) {
    if (item.t === "delim") {
      if (item.n) pushText(out, item.ch.repeat(item.n), item.at, item.at + item.n);
    } else if (item.t === "text") pushText(out, item.v, item.s, item.e);
    else out.push(item);
  }
  return out;
}
