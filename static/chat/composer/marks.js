// Inline markdown in the composer, drawn in a mirror behind the field: the
// parser that renders sent messages (static/chat/markdown.js) decides what is
// code, bold or a link, so the composer never disagrees with the result. The
// mirror holds exactly the field's characters; markers stay, faded. Styles
// must not change glyph widths, or the caret would drift from the text.
import { parseInline } from '../markdown.js';

const esc = (value) => (/[&<>]/.test(value) ? value.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;") : value);

// What any inline markup needs (code, emphasis, links, URLs). A paragraph
// with none of it is plain text, drawn without the parse.
const MARKUP = /[`[<*_~]|https?:\/\/|mailto:/i;

// The last text's paragraphs parsed, by paragraph, from offset 0: a keystroke
// parses again only the paragraph it changed.
let parsedBefore = new Map();

const shifted = (list, by) => list.map((node) => {
  const out = { ...node, s: node.s + by, e: node.e + by };
  if (node.cs != null) {
    out.cs = node.cs + by;
    out.ce = node.ce + by;
  }
  if (node.c) out.c = shifted(node.c, by);
  return out;
});

// HTML for `text` and whether any of it is styled. `issues` ({start, end},
// in order and apart, as the spell check finds them) are spelling marks,
// drawn inside whatever style they fall in.
export function marksHtml(text, issues = []) {
  const parsed = new Map();
  // The first issue that ends after `pos`.
  const after = (pos) => {
    let lo = 0;
    let hi = issues.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (issues[mid].end <= pos) lo = mid + 1;
      else hi = mid;
    }
    return lo;
  };
  const plain = (from, to) => {
    let out = "";
    let pos = from;
    for (let k = after(from); k < issues.length && issues[k].start < to; k += 1) {
      const issue = issues[k];
      const a = Math.max(issue.start, pos);
      const b = Math.min(issue.end, to);
      out += esc(text.slice(pos, a)) + `<span class="chat-misspell" data-i="${issue.start}:${issue.end}">${esc(text.slice(a, b))}</span>`;
      pos = b;
    }
    return out + esc(text.slice(pos, to));
  };
  const mark = (from, to) => (to > from ? `<span class="cm-mark">${esc(text.slice(from, to))}</span>` : "");
  let styled = false;
  const nodes = (list, from, to) => {
    let out = "";
    let pos = from;
    for (const node of list) {
      if (node.s > pos) out += plain(pos, node.s);
      out += draw(node);
      pos = Math.max(pos, node.e);
    }
    return out + (to > pos ? plain(pos, to) : "");
  };
  const wrap = (node, cls, inner) => {
    styled = true;
    return mark(node.s, node.cs) + `<span class="${cls}">${inner}</span>` + mark(node.ce, node.e);
  };
  const draw = (node) => {
    switch (node.t) {
      case "code": return wrap(node, "cm-code", plain(node.cs, node.ce));
      case "em": case "strong": case "del": return wrap(node, "cm-" + node.t, nodes(node.c, node.cs, node.ce));
      case "link": return wrap(node, "cm-link", nodes(node.c, node.cs, node.ce));
      case "image": return wrap(node, "cm-link", plain(node.cs, node.ce));
      case "autolink": return wrap(node, "cm-link", plain(node.cs, node.ce));
      default: return plain(node.s, node.e);
    }
  };
  // `parts` is `html` cut after every newline that no markup or mark spans,
  // so a mirror can redraw only the lines that changed.
  const parts = [];
  let part = "";
  const cut = (from, to) => {
    let pos = from;
    for (let nl = text.indexOf("\n", from); nl >= 0 && nl < to; nl = text.indexOf("\n", nl + 1)) {
      const spans = issues[after(nl + 1)];
      if (spans && spans.start <= nl) continue;
      parts.push(part + plain(pos, nl + 1));
      part = "";
      pos = nl + 1;
    }
    part += plain(pos, to);
  };
  const top = (from, to) => {
    const src = text.slice(from, to);
    if (!MARKUP.test(src)) return cut(from, to);
    const list = parsed.get(src) || parsedBefore.get(src) || parseInline(src);
    parsed.set(src, list);
    let pos = from;
    for (const node of from ? shifted(list, from) : list) {
      if (node.s > pos) cut(pos, node.s);
      if (node.t === "text" || node.t === "br") cut(node.s, node.e);
      else part += draw(node);
      pos = Math.max(pos, node.e);
    }
    if (to > pos) cut(pos, to);
  };
  // Inline markup never crosses a blank line, as in the sent message.
  let pos = 0;
  for (const gap of text.matchAll(/\n[ \t]*\n/g)) {
    top(pos, gap.index);
    cut(gap.index, gap.index + gap[0].length);
    pos = gap.index + gap[0].length;
  }
  top(pos, text.length);
  parts.push(part);
  parsedBefore = parsed;
  return { html: parts.join(""), styled, parts };
}

// Puts `html` into `node`, keeping the nodes that still match: changed text
// and attributes are written in place, and an element is made only where the
// markup gained one. A new element in the composer restyles all of it (up to
// a millisecond, every keystroke); new text in an old one does not.
export function patchHtml(node, html) {
  const scratch = document.createElement("template");
  scratch.innerHTML = html;
  patchNodes(node, scratch.content);
}

function patchNodes(into, from) {
  const want = [...from.childNodes];
  want.forEach((next, i) => {
    const have = into.childNodes[i];
    if (have && have.nodeType === Node.TEXT_NODE && next.nodeType === Node.TEXT_NODE) {
      if (have.data !== next.data) have.data = next.data;
    } else if (have && have.nodeType === Node.ELEMENT_NODE && next.nodeType === Node.ELEMENT_NODE && have.tagName === next.tagName) {
      for (const { name } of [...have.attributes]) if (!next.hasAttribute(name)) have.removeAttribute(name);
      for (const { name, value } of next.attributes) if (have.getAttribute(name) !== value) have.setAttribute(name, value);
      patchNodes(have, next);
    } else if (have) into.replaceChild(next, have);
    else into.appendChild(next);
  });
  while (into.childNodes.length > want.length) into.lastChild.remove();
}

// Italic may slant only where it keeps every glyph's width (monospace, or a
// face without its own italic); otherwise it is tinted. Measured per font.
const italicCache = new Map();
// A width measured before the web fonts arrived belongs to the fallback.
if (typeof document !== "undefined") document.fonts?.ready.then(() => italicCache.clear());
export function italicKeepsWidth(el) {
  const style = window.getComputedStyle(el);
  const font = `${style.fontWeight} ${style.fontSize} ${style.fontFamily}`;
  if (!italicCache.has(font)) {
    const ctx = document.createElement("canvas").getContext("2d");
    const sample = "The quick brown fox jumps over 1,234 lazy dogs.";
    ctx.font = font;
    const upright = ctx.measureText(sample).width;
    ctx.font = "italic " + font;
    italicCache.set(font, Math.abs(ctx.measureText(sample).width - upright) < 0.5);
  }
  return italicCache.get(font);
}
