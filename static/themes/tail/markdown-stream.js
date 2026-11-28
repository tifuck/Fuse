// markdown-stream presentation. Dependencies are live getters supplied by index.js.
export function create(deps) {
// `base`: where `src` starts in its message, for streamMarkdown's renders of
// part of one (renderDetailsBlocks).
function renderMarkdown(src, streaming, catalog, base) {
    if (deps.detailProbe) return deps.escapeHtml(String(src || ""));
    return deps.renderDetailsBlocks(String(src || ""), catalog, streaming, base) || (streaming ? "" : "<p></p>");
  }

function patchMarkdown(target, html) {
    patchMarkdownFrom(target, html, 0);
  }

function patchMarkdownFrom(target, html, skipCount) {
    // The frozen prefix is never re-diffed: isEqualNode is a deep compare,
    // so touching it would reintroduce the O(message) per-event cost this
    // splitting exists to remove.
    syncNodes(target, htmlNodes(html), skipCount > 0 && target.childNodes[skipCount - 1] ? skipCount : 0);
  }

function htmlNodes(html) {
    const template = document.createElement("template");
    template.innerHTML = html;
    return [...template.content.childNodes];
  }

// Brings parent's children from index `skip` on in line with `nodes`, which
// move in where they differ.
function syncNodes(parent, nodes, skip) {
    let current = skip ? parent.childNodes[skip - 1].nextSibling : parent.firstChild;
    for (const fresh of nodes) {
      if (!current) { parent.appendChild(fresh); continue; }
      const next = current.nextSibling;
      if (!current.isEqualNode(fresh)) {
        if (current.nodeType === Node.TEXT_NODE && fresh.nodeType === Node.TEXT_NODE) {
          if (fresh.data.startsWith(current.data)) current.appendData(fresh.data.slice(current.data.length));
          else current.data = fresh.data;
        } else if (current.nodeType === Node.ELEMENT_NODE && fresh.nodeType === Node.ELEMENT_NODE && current.tagName === fresh.tagName) {
          // A large code block filling in its highlight (markdown-syntax.js
          // fillHighlight) already reads as the fresh one: it is left to finish.
          if (!(current.tagName === "CODE" && current.querySelector("[data-hljs-wait]")?._hljsFill && current.textContent === fresh.textContent)) {
            const keepOpen = current.tagName === "DETAILS" && current.dataset.mdDetails === fresh.dataset.mdDetails;
            for (const attr of [...current.attributes]) if (!(keepOpen && attr.name === "open") && !fresh.hasAttribute(attr.name)) current.removeAttribute(attr.name);
            for (const attr of [...fresh.attributes]) if (!(keepOpen && attr.name === "open") && current.getAttribute(attr.name) !== attr.value) current.setAttribute(attr.name, attr.value);
            syncNodes(current, [...fresh.childNodes], 0);
          }
        } else parent.replaceChild(fresh, current);
      }
      current = next;
    }
    while (current) { const next = current.nextSibling; current.remove(); current = next; }
  }

function mdStableBoundary(text, from = 0, item = 0) {
    // Blocks before the last one are final, and so are the items of a list
    // or table before its last (static/chat/markdown.js). `from` and `item`
    // are the cuts already frozen at: the text before them is not read again.
    // Whole lines only: a line still being typed can change what the lines
    // before it are.
    const whole = text.slice(0, text.lastIndexOf("\n") + 1);
    const cut = deps.stableBoundary(whole, from, item);
    // Except a fence line: it can close a fence that only counts once it
    // closes, which turns blocks before it into code. Nothing past where the
    // last block starts read with it is frozen then; before `from`,
    // streamMarkdown draws it all again.
    if (/^[ \t]*(?:`{3,}|~{3,})[ \t]*$/.test(text.slice(whole.length))) {
      const block = deps.stableBoundary(text, from).block;
      if (block < cut.block) return { block, item: 0, code: 0 };
    }
    return cut;
  }

function _mdNodeKey(node) {
    if (node.nodeType === Node.TEXT_NODE) return node.nodeValue;
    // A disclosure the reader opened or closed still matches its markup.
    const html = node.outerHTML;
    return html.includes("<details") ? html.replace(/<details\b[^>]*>/g, (tag) => tag.replace(/ open=""/, "")) : html;
  }

const _mdAligned = (live, fresh) => live.length === fresh.length && live.every((node, i) => _mdNodeKey(node) === _mdNodeKey(fresh[i]));

// Where a list or table keeps its items: the list, or the table's body.
function _mdItemBox(node) {
    if (node?.nodeName === "OL" || node?.nodeName === "UL") return node;
    const table = node?.nodeName === "TABLE" ? node : node?.childElementCount === 1 && node.firstElementChild.nodeName === "TABLE" ? node.firstElementChild : null;
    return table?.tBodies[0] || null;
  }

// The items in a fresh render of part of a list or table, when it is drawn
// like the live one (`like`).
function _mdFreshItems(nodes, like) {
    const first = nodes[0];
    if (!first || first.nodeName !== like.nodeName || first.className !== like.className) return null;
    const box = _mdItemBox(first);
    return box ? [...box.childNodes] : null;
  }

// A table's head and separator lines, which its rows are read under.
function _mdTableHead(text, at) {
    const next = (i) => { const end = text.indexOf("\n", i); return end < 0 ? text.length : end + 1; };
    while (at < text.length && !text.slice(at, next(at)).trim()) at = next(at);
    return text.slice(at, next(next(at)));
  }

// While an open code block is all that streams, its new lines are appended to
// its text: what drawing it again would give, as its lines share no indent
// (trimFence) and the newlines at its end wait for text to follow them. False
// when more could change: a fence line (it may close the block), a <details>
// tag, a CR.
function _mdAppendToFence(el, text) {
    const fence = el._mdFence;
    const from = el._mdText.length;
    const touched = text.slice(text.lastIndexOf("\n", from - 1) + 1);
    if (!fence.code.isConnected || /\r|<\/?details|^[ \t]*(?:`{3,}|~{3,})[ \t]*$/im.test(touched)) return false;
    const parts = text.slice(from).split("\n");
    // Leading tabs widen to four spaces (static/chat/markdown.js expandTabs),
    // on the line still being typed too while it is only indentation.
    parts.forEach((part, i) => { if (i || fence.lead) parts[i] = part.replace(/^[ \t]+/, (lead) => lead.replace(/\t/g, "    ")); });
    fence.lead = /^[ \t]*$/.test(parts[parts.length - 1]) && (parts.length > 1 || fence.lead);
    const add = "\n".repeat(fence.pending) + parts.join("\n");
    let end = add.length;
    while (end && add[end - 1] === "\n") end -= 1;
    fence.pending = add.length - end;
    if (end) {
      const last = fence.code.lastChild;
      if (last?.nodeType === Node.TEXT_NODE) last.appendData(add.slice(0, end));
      else fence.code.appendChild(document.createTextNode(add.slice(0, end)));
    }
    el._mdText = text;
    return true;
  }

function streamMarkdown(el, text, writing, catalog) {
    const catalogKey = catalog.join("\n") + "\u0000" + Boolean(writing);
    const reset = el._mdCatalog !== catalogKey || (el._mdText && !text.startsWith(el._mdText));
    if (!reset && el._mdFence && _mdAppendToFence(el, text)) return;
    // While the reply streams, a long tail is drawn again at most every
    // 100 ms; the latest text always lands, from this call or a timer.
    const now = performance.now();
    if (!reset && writing && text.length - (el._mdItem || el._mdAnchor || 0) > 4096 && now - el._mdAt < 100) {
      el._mdPending = [text, writing, catalog];
      if (!el._mdTimer) {
        el._mdTimer = setTimeout(() => {
          el._mdTimer = 0;
          if (el.isConnected && el._mdPending) streamMarkdown(el, ...el._mdPending);
        }, 100 - (now - el._mdAt));
      }
      return;
    }
    clearTimeout(el._mdTimer);
    el._mdTimer = 0;
    el._mdPending = null;
    el._mdAt = now;
    el._mdFence = null;
    let anchor = reset ? 0 : (el._mdAnchor || 0);
    let frozen = reset ? 0 : (el._mdFrozen || 0);
    let item = reset ? 0 : (el._mdItem || 0);
    let items = reset ? 0 : (el._mdItems || 0);
    const cut = mdStableBoundary(text, anchor, item);
    // A fence that only counts once it closes turned frozen blocks into code.
    if (cut.block < anchor) anchor = frozen = item = items = 0;
    if (cut.block > anchor) {
      const delta = htmlNodes(renderMarkdown(text.slice(anchor, cut.block), writing, catalog, anchor));
      // Misaligned: freeze nothing this round and re-render from the old
      // anchor so the visible region is reconciled against the full text.
      if (_mdAligned([...el.childNodes].slice(frozen, frozen + delta.length), delta)) {
        frozen += delta.length;
        anchor = cut.block;
        item = items = 0;
      }
    }
    // A list or table that is the last block: its items before the last one
    // are frozen too, and only what follows them is drawn again.
    const block = el.childNodes[frozen];
    const box = cut.item && cut.block === anchor ? _mdItemBox(block) : null;
    let drawn = false;
    if (box) {
      const head = box.nodeName === "TBODY" ? _mdTableHead(text, anchor) : "";
      const part = (from, to) => renderMarkdown((from === anchor ? "" : head) + text.slice(from, to), writing, catalog, from === anchor ? from : from - head.length);
      if (cut.item > item) {
        const fresh = _mdFreshItems(htmlNodes(part(item || anchor, cut.item)), block);
        if (fresh && _mdAligned([...box.childNodes].slice(items, items + fresh.length), fresh)) {
          items += fresh.length;
          item = cut.item;
        }
      }
      const nodes = item ? htmlNodes(part(item, text.length)) : [];
      const fresh = item && _mdFreshItems(nodes, block);
      if (fresh) {
        syncNodes(box, fresh, items);
        syncNodes(el, nodes.slice(1), frozen + 1);
        drawn = true;
      }
    }
    if (!drawn) {
      item = items = 0;
      patchMarkdownFrom(el, renderMarkdown(text.slice(anchor), writing, catalog, anchor), frozen);
      // An open code block that is all the tail grows by appending to it.
      const tail = el.childNodes[frozen];
      const code = cut.code && cut.block === anchor && !tail?.nextSibling && tail?.matches?.("[data-code-open]") ? tail.querySelector("pre > code") : null;
      if (code && /(?:^|\n)\S/.test(text.slice(cut.code)) && !text.includes("\r", cut.code)) {
        let pending = 0;
        while (text[text.length - 1 - pending] === "\n") pending += 1;
        el._mdFence = { code, pending, lead: /^[ \t]*$/.test(text.slice(text.lastIndexOf("\n") + 1)) };
      }
    }
    el._mdAnchor = anchor;
    el._mdFrozen = frozen;
    el._mdItem = item;
    el._mdItems = items;
    el._mdText = text;
    el._mdCatalog = catalogKey;
  }

function revealCut(text, from, to) {
    if (to >= text.length) return text.length;
    const tail = text.slice(to, to + 14);
    const end = tail.search(/\s/);
    return end >= 0 ? to + end + 1 : to;
  }

function revealNow(md, text, writing, catalog) {
    if (md._revealRaf) cancelAnimationFrame(md._revealRaf);
    md._revealRaf = 0;
    md._revealTarget = text;
    md._revealShown = text.length;
    md._revealRate = 0;
    streamMarkdown(md, text, writing, catalog);
  }

function revealTick(md) {
    md._revealRaf = 0;
    if (!md.isConnected) return;
    const { _revealTarget: text, _revealCatalog: catalog } = md;
    const now = performance.now();
    const dt = now - (md._revealAt || now - 16);
    md._revealAt = now;
    // A throttled or hidden tab must not drip text out at the paced rate.
    if (document.hidden || dt > 400 || deps.reduceMotion.matches) {
      md._src = md._revealSrc;
      revealNow(md, text, md._revealWriting, catalog);
      return;
    }
    const backlog = text.length - md._revealShown;
    if (backlog <= 0) return;
    const step = backlog <= deps.REVEAL_CALM ? backlog : Math.max(1, Math.round(md._revealRate * Math.min(dt, 64)));
    md._revealShown = revealCut(text, md._revealShown, md._revealShown + step);
    const done = md._revealShown >= text.length;
    streamMarkdown(md, done ? text : text.slice(0, md._revealShown), done ? md._revealWriting : true, catalog);
    if (done) md._src = md._revealSrc;
    // Re-rendered code blocks keep a position the reader scrolled them to.
    // Writing scrollLeft forces a layout, so blocks never scrolled are skipped.
    if (md._revealPre?.some(Boolean)) md.querySelectorAll("pre").forEach((el, i) => {
      const saved = md._revealPre[i];
      if (saved && (saved[0] || saved[1])) { el.scrollLeft = saved[0]; el.scrollTop = saved[1]; }
    });
    if (!done) md._revealRaf = requestAnimationFrame(() => revealTick(md));
  }

function paintContentBlock(md, text, writing, catalog, srcKey) {
    const paced = !deps.reduceMotion.matches && !document.hidden && (writing || md._revealRaf);
    if (!paced) {
      md._src = srcKey;
      revealNow(md, text, writing, catalog);
      return;
    }
    const first = md._revealTarget === undefined;
    const continues = !first && text.startsWith(md._revealTarget);
    // Text that was already there (a thread opened mid-reply) is not streamed in.
    if (first) md._revealShown = text.length > deps.REVEAL_FIRST ? text.length : 0;
    else if (!continues) md._revealShown = text.length;
    const grew = md._revealTarget !== text;
    md._revealTarget = text;
    md._revealCatalog = catalog;
    md._revealWriting = writing;
    md._revealSrc = srcKey;
    const backlog = text.length - md._revealShown;
    if (grew) md._revealRate = backlog / deps.REVEAL_MS;
    // Nothing to pace: a short reply, a calm stream's next few characters.
    // They show in this very paint, not a frame later.
    if (backlog <= deps.REVEAL_CALM) {
      md._src = srcKey;
      revealNow(md, text, writing, catalog);
      return;
    }
    // Recorded as the reader scrolls a code block, instead of reading every
    // block's position (a forced layout) on each streamed chunk.
    if (!md._revealPre) {
      md._revealPre = [];
      md.addEventListener("scroll", (event) => {
        if (event.target.tagName !== "PRE") return;
        md._revealPre[[...md.querySelectorAll("pre")].indexOf(event.target)] = [event.target.scrollLeft, event.target.scrollTop];
      }, { capture: true, passive: true });
    }
    if (!md._revealRaf) {
      md._revealAt = 0;
      md._revealRaf = requestAnimationFrame(() => revealTick(md));
    }
  }

  return { renderMarkdown, patchMarkdown, patchMarkdownFrom, mdStableBoundary, _mdNodeKey, streamMarkdown, revealCut, revealNow, revealTick, paintContentBlock };
}
