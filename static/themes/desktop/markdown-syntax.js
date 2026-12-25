// markdown-syntax presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
function citeHost(url) {
    try {
      return new URL(url).hostname.replace(/^www\./, "") || url;
    } catch (_) {
      return url;
    }
  }

function citeUrlFromPayload(payload, catalog) {
    const parts = String(payload || "")
      .split(/\uE202/)
      .map((part) => part.trim())
      .filter(Boolean);
    for (const part of parts) {
      const url = deps.safeUrl(part);
      if (url && /^https?:/i.test(url)) return url;
    }
    const joined = parts.join(" ");
    const indexed = joined.match(/turn\d+(?:search|news|ref)(\d+)/i) || joined.match(/(?:search|news|ref)(\d+)/i);
    if (indexed && catalog && catalog.length) {
      const url = catalog[Number(indexed[1])];
      if (url) return url;
    }
    return "";
  }

function rewriteCites(text, catalog, streaming) {
    let out = String(text || "").replace(/[\uE200\uE206]cite\uE202([^\uE201]*)\uE201/gi, (_, payload) => {
      const url = citeUrlFromPayload(payload, catalog);
      return url ? `[${citeHost(url)}](${url})` : "";
    });
    if (streaming) out = out.replace(/[\uE200\uE206]cite(?:\uE202[^\uE201]*)?$/i, "");
    else out = out.replace(/[\uE200-\uE20F]/g, "");
    // Bounded label: an unbounded one backtracks over every unmatched "[".
    out = out.replace(/\[([^\]\n]{1,300})\]\((https?:\/\/[^)\s]+)\)(?:\s+\2)?/g, "[$1]($2)");
    return out;
  }

function linkHtml(url, label, cls) {
    // Relative /a/<id>, or the same page as a full link on this site (a
    // share URL built from PUBLIC_BASE_URL).
    let art = url.match(/^\/a\/([A-Za-z0-9_-]+)$/);
    if (!art && typeof location !== "undefined") {
      const full = url.match(/^https?:\/\/([^/?#]+)\/a\/([A-Za-z0-9_-]+)$/i);
      if (full && full[1].toLowerCase() === location.host.toLowerCase()) art = [url, full[2]];
    }
    if (art) {
      return `<a class="chat-md-artifact" href="${deps.escapeHtml(url)}" data-open-artifact="${deps.escapeHtml(art[1])}">${label}</a>`;
    }
    let klass = cls || "";
    if (!klass && /^https?:/i.test(url)) {
      try {
        const host = new URL(url).hostname.replace(/^www\./, "");
        if (label === host || label === url) klass = "chat-md-cite";
      } catch (_) {}
    }
    const attr = klass ? ` class="${klass}"` : "";
    const extra = /^mailto:/i.test(url) ? "" : ' target="_blank" rel="noopener noreferrer"';
    return `<a${attr} href="${deps.escapeHtml(url)}"${extra}>${label}</a>`;
  }

// Inline markdown (static/chat/markdown.js parses it) as HTML. `ctx` carries
// the citation catalog and whether the text is still streaming.
function renderInline(text, ctx = {}) {
    const src = rewriteCites(text, ctx.catalog || [], ctx.streaming);
    return renderNodes(deps.parseInline(src));
  }

function renderNodes(nodes) {
    return nodes.map((node) => {
      switch (node.t) {
        case "text": return deps.escapeHtml(node.v);
        case "code": return `<code>${deps.escapeHtml(node.v)}</code>`;
        case "br": return "<br>";
        case "em": return `<em>${renderNodes(node.c)}</em>`;
        case "strong": return `<strong>${renderNodes(node.c)}</strong>`;
        case "del": return `<del>${renderNodes(node.c)}</del>`;
        case "link": {
          const label = renderNodes(node.c);
          const url = deps.safeUrl(node.href);
          return url ? linkHtml(url, label || deps.escapeHtml(url)) : label;
        }
        // Remote images are CSP-blocked (img-src 'self' data:), so image syntax
        // renders as a link to the source instead of a permanently broken <img>.
        case "image": {
          const url = deps.safeUrl(node.href);
          const alt = deps.escapeHtml(node.alt);
          return url && /^https?:/i.test(url) ? linkHtml(url, alt || deps.escapeHtml(url)) : alt;
        }
        case "autolink": {
          const url = deps.safeUrl(node.href);
          return url ? linkHtml(url, deps.escapeHtml(node.label)) : deps.escapeHtml(node.label);
        }
        default: return "";
      }
    }).join("");
  }

function trimFence(code) {
    const lines = String(code || "").replace(/^\n+/, "").replace(/\n+$/, "").split("\n");
    let pad = null;
    for (const line of lines) {
      // Only spaces are shared padding: tabs can be Makefile recipe markers.
      const n = line.search(/[^ ]/);
      if (n < 0) continue;
      pad = pad === null ? n : Math.min(pad, n);
      if (pad === 0) break;
    }
    if (!pad) return lines.join("\n");
    return lines.map((line) => line.slice(pad)).join("\n");
  }

function codeLanguage(lang) {
    const name = String(lang || "").toLowerCase().split(/\s+/)[0];
    const aliases = {
      "c++": "cpp", cc: "cpp", cxx: "cpp", hpp: "cpp",
      cs: "csharp", html: "xml", py3: "python", python3: "python",
      jsonc: "json", node: "javascript", postgres: "sql", postgresql: "sql",
      sqlite: "sql", console: "shell", patch: "diff", udiff: "diff",
    };
    return aliases[name] || name;
  }

// `idle`: a block of at least _HLJS_WORKER_MIN characters not highlighted
// before is drawn plain and highlighted off the main thread, in a worker
// (hljsWorker) or, when none can run, once the page is idle and only past
// _HLJS_IDLE_MIN (fillHighlight). swapHighlight puts the result in.
function highlightCode(lang, code, idle = false) {
    const source = String(code || "");
    if (deps.detailProbe) return deps.escapeHtml(source);
    const language = codeLanguage(lang);
    if (!window.hljs && language && source && source.length <= 100000 && loadHljs()) return waitHtml(language, source);
    if (!window.hljs || !language || source.length > 100000 || !window.hljs.getLanguage(language)) {
      return deps.escapeHtml(source);
    }
    const key = language + "\u0000" + source;
    // Still plain on the page until its swap is done: a render drawing it
    // highlighted at once would restyle the whole block in one frame.
    if (idle && _hljsAway.has(key)) return waitHtml(language, source);
    const cached = _hljsCache.get(key);
    if (cached !== undefined) {
      // The least recently used entry leaves first: a hit moves to the back.
      _hljsCache.delete(key);
      _hljsCache.set(key, cached);
      return cached;
    }
    if (idle && source.length >= _HLJS_WORKER_MIN && hljsWorker()) {
      const id = ++_hljsSeq;
      _hljsAway.add(key);
      _hljsJobs.set(id, { key, language, source });
      clearTimeout(_hljsWorkerEnd);
      _hljsWorker.postMessage({ id, language, source });
      return waitHtml(language, source);
    }
    if (idle && source.length > _HLJS_IDLE_MIN) {
      queueHighlight();
      return waitHtml(language, source);
    }
    let html;
    try {
      html = window.hljs.highlight(source, { language, ignoreIllegals: true }).value;
    } catch (_) {
      return deps.escapeHtml(source);
    }
    keepHighlight(key, html);
    return html;
  }

const waitHtml = (language, source) => `<span data-hljs-wait="${deps.escapeHtml(language)}">${deps.escapeHtml(source)}</span>`;

function keepHighlight(key, html) {
    if (_hljsCache.size >= _HLJS_CACHE_MAX) _hljsCache.delete(_hljsCache.keys().next().value);
    _hljsCache.set(key, html);
  }

// One worker for the page (static/chat/highlight-worker.js), loading the same
// highlight.js, so its result is the page's own. Started with the first block
// that needs it and ended after a minute without one; false for good when it
// cannot run (no Worker, the CSP, a failed load), and the page highlights
// itself.
function hljsWorker() {
    if (_hljsWorker !== null) return _hljsWorker;
    try {
      const src = JSON.parse(document.getElementById("hljs-src")?.textContent || '""');
      if (!src || typeof Worker !== "function") throw new Error("no worker");
      _hljsWorker = new Worker(new URL("../../chat/highlight-worker.js", import.meta.url));
      _hljsWorker.onmessage = ({ data }) => {
        const job = _hljsJobs.get(data.id);
        if (!job) return;
        _hljsJobs.delete(data.id);
        if (!_hljsJobs.size) _hljsWorkerEnd = setTimeout(endWorker, 60000);
        // As in the page when highlight.js throws: the text, not kept.
        swapHighlight(job.key, job.language, job.source, data.html ?? deps.escapeHtml(job.source), data.html != null);
      };
      _hljsWorker.onerror = _hljsWorker.onmessageerror = () => {
        endWorker();
        _hljsWorker = false;
        for (const job of _hljsJobs.values()) _hljsAway.delete(job.key);
        _hljsJobs.clear();
        queueHighlight();
      };
      _hljsWorker.postMessage({ hljs: new URL(src, location.href).href });
    } catch (_) {
      _hljsWorker = false;
    }
    return _hljsWorker;
  }

function endWorker() {
    clearTimeout(_hljsWorkerEnd);
    if (_hljsWorker) _hljsWorker.terminate();
    _hljsWorker = null;
  }

function queueHighlight() {
    if (_hljsIdle) return;
    _hljsIdle = true;
    if (window.requestIdleCallback) requestIdleCallback(fillHighlight, { timeout: 1000 });
    else setTimeout(fillHighlight, 50);
  }

// Without a worker: the next block highlightCode drew plain is highlighted
// here, once the page is idle.
function fillHighlight() {
    _hljsIdle = false;
    if (!window.hljs) return;
    for (const wait of document.querySelectorAll("[data-hljs-wait]")) {
      const language = wait.dataset.hljsWait;
      const source = wait.textContent;
      const key = language + "\u0000" + source;
      if (wait._hljsFill || _hljsAway.has(key)) continue;
      _hljsAway.add(key);
      swapHighlight(key, language, source, highlightCode(language, source), false);
      queueHighlight();
      return;
    }
  }

// Puts a block's highlighted html in place of each plain [data-hljs-wait]
// span of it, at most _HLJS_FRAME elements a frame: one write for most
// blocks, a few for a long one. Every element is matched against all of the
// page's selectors that no class narrows down (hundreds), so restyling
// thousands of spans in one frame stalled it. A span drawn again meanwhile
// (patchMarkdown leaves one being filled alone) is looked up again; `keep`
// puts the html in the cache once all are done.
function swapHighlight(key, language, source, html, keep) {
    _hljsSwaps.push({ key, language, source, html, keep, at: 0, targets: null, seen: new Set() });
    if (!_hljsSwapFrame) _hljsSwapFrame = requestAnimationFrame(applySwaps);
  }

function applySwaps() {
    _hljsSwapFrame = 0;
    let budget = _HLJS_FRAME;
    while (_hljsSwaps.length && budget > 0) {
      const job = _hljsSwaps[0];
      job.targets ||= [...document.querySelectorAll("[data-hljs-wait]")].filter((el) =>
        !el._hljsFill && !job.seen.has(el) && el.dataset.hljsWait === job.language && el.textContent === job.source);
      const wait = job.targets[0];
      if (!wait) {
        _hljsSwaps.shift();
        _hljsAway.delete(job.key);
        if (job.keep) keepHighlight(job.key, job.html);
        continue;
      }
      wait._hljsFill = true;
      job.seen.add(wait);
      const [end, weight] = htmlPiece(job.html, job.at, budget);
      // What does not fit goes first in the next frame.
      if (weight > budget && budget < _HLJS_FRAME) break;
      // Parsed a piece at a time too: the whole of a long block took tens
      // of milliseconds.
      const template = document.createElement("template");
      template.innerHTML = job.html.slice(job.at, end);
      const text = template.content.textContent;
      const plain = wait.firstChild;
      const done = end === job.html.length;
      if (!wait.isConnected || wait.childNodes.length !== 1 || plain.nodeType !== Node.TEXT_NODE || plain.data.slice(0, text.length) !== text) {
        wait._hljsFill = false;
      } else if (done) {
        wait.replaceWith(template.content);
        budget -= weight;
      } else {
        wait.before(template.content);
        plain.deleteData(0, text.length);
        job.at = end;
        budget -= weight;
        continue;
      }
      job.targets.shift();
      if (!job.targets.length) job.targets = null;
      job.at = 0;
    }
    if (_hljsSwaps.length) _hljsSwapFrame = requestAnimationFrame(applySwaps);
  }

// Where the next piece of highlighted html from `from` ends, and how many
// elements it holds: whole top-level spans until `budget`, so a piece never
// splits a text node (highlight.js writes spans only, and text holds no "<").
function htmlPiece(html, from, budget) {
    const tag = /<(\/?)span\b/g;
    tag.lastIndex = from;
    let depth = 0;
    let count = 0;
    for (let m = tag.exec(html); m; m = tag.exec(html)) {
      if (m[1]) depth -= 1;
      else if (!depth && count >= budget) return [m.index, count];
      else {
        depth += 1;
        count += 1;
      }
    }
    return [html.length, count];
  }

// highlight.js loads the first time a block asks for a language; the page
// names its versioned URL (templates/chat.html, #hljs-src). Until it lands,
// text is drawn plain in a [data-hljs-wait] span, highlighted in place once it
// does. False when it cannot load: the text stays plain.
function loadHljs() {
    if (_hljsLoad) return _hljsLoad !== "failed";
    let src = "";
    try { src = JSON.parse(document.getElementById("hljs-src")?.textContent || '""'); } catch (_) {}
    if (!src) { _hljsLoad = "failed"; return false; }
    _hljsLoad = document.createElement("script");
    _hljsLoad.src = src;
    _hljsLoad.onerror = () => { _hljsLoad = "failed"; };
    // Long blocks go to the worker or the idle queue: highlighting every
    // waiting block here at once stalled the page as the library landed.
    _hljsLoad.onload = () => document.querySelectorAll("[data-hljs-wait]").forEach((el) => {
      const html = highlightCode(el.dataset.hljsWait, el.textContent, true);
      if (!html.startsWith("<span data-hljs-wait=")) el.outerHTML = html;
    });
    document.head.appendChild(_hljsLoad);
    return true;
  }

// open: a fence still being streamed. It is drawn as plain text, so each
// frame only appends to its text node instead of highlighting and diffing
// the whole block again; it is highlighted once, when it closes or the reply
// ends (data-code-open tells transcript.js that one is still plain).
function renderFence(lang, code, open, idle = false, name = lang) {
    const label = deps.escapeHtml(name || "code");
    const body = open ? deps.escapeHtml(trimFence(code)) : highlightCode(lang, trimFence(code), idle);
    return `<div class="chat-code"${open ? " data-code-open" : ""}><div class="chat-code-head"><span>${label}</span><button type="button" class="chat-icon-btn" data-copy-code title="Copy" aria-label="Copy">${ACTION_ICONS.copy}</button></div><pre><code>${body}</code></pre></div>`;
  }

function renderHeading(token, ctx) {
    return `<h${token.level}>${renderInline(token.text, ctx)}</h${token.level}>`;
  }

function renderTable(token, ctx) {
    const cell = (tag, text, i) => {
      const align = token.align[i];
      return `<${tag}${align ? ` style="text-align:${align}"` : ""}>${renderInline(text, ctx)}</${tag}>`;
    };
    const width = token.head.length;
    const row = (cells, tag) => `<tr>${Array.from({ length: width }, (_, i) => cell(tag, cells[i] || "", i)).join("")}</tr>`;
    return `<div class="chat-md-table"><table><thead>${row(token.head, "th")}</thead><tbody>${token.rows.map((cells) => row(cells, "td")).join("")}</tbody></table></div>`;
  }

// A list item's first paragraph sits in the <li> itself; what follows (more
// paragraphs, code, nested lists) renders as blocks under it.
function renderList(token, ctx) {
    const tag = token.ordered ? "ol" : "ul";
    const open = token.ordered && token.start !== 1 ? `<ol start="${token.start}">` : `<${tag}>`;
    const items = token.items.map((item) => {
      const [first, ...rest] = item.children;
      const lead = first && first.type === "paragraph" ? renderInline(first.text, ctx) : "";
      const body = renderTokens(lead ? rest : item.children, ctx);
      // A drawn box: global form styles would restyle a real <input>.
      const box = item.task === null ? "" : `<span class="chat-md-check${item.task ? " is-done" : ""}" role="checkbox" aria-checked="${item.task}" aria-disabled="true"></span>`;
      return `<li${box ? ' class="chat-md-task"' : ""}>${box}${lead}${body}</li>`;
    });
    return open + items.join("") + `</${tag}>`;
  }

function renderQuote(token, ctx) {
    const body = renderTokens(token.children, ctx);
    if (token.alert) {
      return `<blockquote class="chat-md-alert is-${token.alert}"><span class="chat-md-alert-label">${MD_ALERTS[token.alert]}</span>${body}</blockquote>`;
    }
    return `<blockquote>${body}</blockquote>`;
  }

function renderTokens(tokens, ctx) {
    return tokens.map((token) => {
      switch (token.type) {
        case "paragraph": return `<p>${renderInline(token.text, ctx)}</p>`;
        case "heading": return renderHeading(token, ctx);
        case "hr": return "<hr>";
        case "code": return renderFence(token.lang, token.text, Boolean(ctx.streaming) && !token.closed, ctx.base != null, token.label);
        case "quote": return renderQuote(token, ctx);
        case "list": return renderList(token, ctx);
        case "table": return renderTable(token, ctx);
        case "details": {
          const summary = (token.summary && renderInline(token.summary, ctx)) || "Details";
          return `<details class="chat-md-details" data-md-details="${(ctx.base || 0) + token.offset}"${token.open ? " open" : ""}><summary>${summary}</summary>${renderTokens(token.children, ctx)}</details>`;
        }
        default: return "";
      }
    }).join("");
  }

// Markdown, <details> included (static/chat/markdown.js parses both). `base`:
// where `text` starts in its message, for a stream's render of part of one
// (markdown-stream.js). A disclosure's id is its offset in the message, so it
// keeps its id and open state however much of the message a render draws,
// and large code blocks highlight when the page is idle.
function renderDetailsBlocks(text, catalog, streaming, base) {
    return renderTokens(deps.parseBlocks(text), { catalog: catalog || [], streaming, base });
  }

function looksLikeDiff(text) {
    const lines = String(text || "").split("\n");
    if (lines.length < 2) return false;
    const hits = lines.filter((line) => /^(@@ |\+\+\+ |--- |diff --git |index |\+[^+]|-[^-])/.test(line)).length;
    return hits >= 2;
  }

function renderAnsi(text) {
    const src = String(text || "");
    if (!/\x1b\[/.test(src)) return deps.escapeHtml(src);
    let html = "";
    let i = 0;
    let bold = false;
    let underline = false;
    let color = "";
    const open = () => {
      const cls = [bold ? "is-bold" : "", underline ? "is-underline" : "", color ? "ansi-" + color : ""].filter(Boolean);
      return cls.length ? `<span class="${cls.join(" ")}">` : "";
    };
    let wrap = open();
    const flush = (chunk) => {
      if (!chunk) return;
      html += wrap ? wrap + deps.escapeHtml(chunk) + "</span>" : deps.escapeHtml(chunk);
    };
    while (i < src.length) {
      const esc = src.indexOf("\x1b[", i);
      if (esc === -1) {
        flush(src.slice(i));
        break;
      }
      flush(src.slice(i, esc));
      const end = src.indexOf("m", esc + 2);
      if (end === -1 || end - esc > 24) {
        flush(src.slice(esc, esc + 1));
        i = esc + 1;
        continue;
      }
      const codes = src.slice(esc + 2, end).split(";").map((n) => Number(n) || 0);
      codes.forEach((code) => {
        if (code === 0) { bold = false; underline = false; color = ""; }
        else if (code === 1) bold = true;
        else if (code === 4) underline = true;
        else if (code === 22) bold = false;
        else if (code === 24) underline = false;
        else if (code === 39) color = "";
        else if (ANSI_COLORS[code]) color = ANSI_COLORS[code];
      });
      wrap = open();
      i = end + 1;
    }
    return html;
  }

const ACTION_ICONS = {
    copy: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><rect x="5.5" y="5.5" width="7" height="8" rx="1.3" fill="none" stroke="currentColor" stroke-width="1.4"/><path d="M10.5 5.5V4.2A1.2 1.2 0 0 0 9.3 3H4.2A1.2 1.2 0 0 0 3 4.2v7.1A1.2 1.2 0 0 0 4.2 12.5H5.5" fill="none" stroke="currentColor" stroke-width="1.4"/></svg>',
    copied: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3.6 8.6l3 3 5.8-6.6" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    edit: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M9.2 3.4l3.4 3.4L6 13.4H2.6v-3.4zM8.1 4.5l3.4 3.4" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linejoin="round"/></svg>',
    retry: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M12.6 8A4.6 4.6 0 1 1 11.3 4.2" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/><path d="M11.2 2.4v2.6h-2.6" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    more: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="4" cy="8" r="1.05" fill="currentColor"/><circle cx="8" cy="8" r="1.05" fill="currentColor"/><circle cx="12" cy="8" r="1.05" fill="currentColor"/></svg>',
    rewind: '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3.4 8a4.6 4.6 0 1 0 1.4-3.3" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/><path d="M3.2 3.4v2.7h2.7" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>',
  };

const _hljsCache = new Map();

const _HLJS_CACHE_MAX = 600;

// Highlighting moves off the main thread from this many characters (about
// 65 lines), or without a worker from _HLJS_IDLE_MIN.
const _HLJS_WORKER_MIN = 4000;

const _HLJS_IDLE_MIN = 8000;

// Highlighted elements put in per frame (applySwaps): 10-20 ms of restyling
// and layout.
const _HLJS_FRAME = 500;

let _hljsIdle = false;

let _hljsWorker = null;

let _hljsWorkerEnd = 0;

let _hljsSeq = 0;

const _hljsJobs = new Map();

const _hljsAway = new Set();

const _hljsSwaps = [];

let _hljsSwapFrame = 0;

let _hljsLoad = null;

const MD_ALERTS = { note: "Note", tip: "Tip", important: "Important", warning: "Warning", caution: "Caution" };

const ANSI_COLORS = { 30: "black", 31: "red", 32: "green", 33: "yellow", 34: "blue", 35: "magenta", 36: "cyan", 37: "white", 90: "bright-black", 91: "bright-red", 92: "bright-green", 93: "bright-yellow", 94: "bright-blue", 95: "bright-magenta", 96: "bright-cyan", 97: "bright-white" };

  return { citeHost, citeUrlFromPayload, rewriteCites, linkHtml, renderInline, renderNodes, trimFence, codeLanguage, highlightCode, renderFence, renderHeading, renderTable, renderList, renderQuote, renderTokens, renderDetailsBlocks, looksLikeDiff, renderAnsi, ACTION_ICONS, _hljsCache, _HLJS_CACHE_MAX, MD_ALERTS, ANSI_COLORS };
}
