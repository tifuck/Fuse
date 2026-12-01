// The assistant thread: user and assistant bubbles, the brief folded in as a
// bubble where the user started talking, receipts for the assistant's tool
// calls, and the question and confirm cards. Repaints only what changed.
import { askOf, isUserTurn, pendingQuestion, proposalOf } from "./state.js";
import { esc, renderMarkdown } from "./md.js";
import { threadProposal, threadQuestion } from "./cards.js";

const RECEIPTS = {
  list_work: "Looked over your chats",
  find_chat: "Looked up a chat",
  read_chat: "Read a chat",
  send_to_chat: "Sent a message",
  start_chat: "Started a chat",
  stop_run: "Stopped a run",
  resume_run: "Resumed a run",
  answer_ask: "Answered a permission ask",
  recall_conversation: "Looked back at your conversation",
  web_search: "Searched the web",
  read_url: "Read a page",
};

const receiptLabel = (t) => RECEIPTS[t.name] || String(t.name || "tool").replace(/_/g, " ").replace(/^\w/, (c) => c.toUpperCase());
const live = (t) => ["running", "progress", "queued"].includes(t.status);
const hm = (d) => d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

export function createThread(el, ctx) {
  const nodes = new Map();
  const mdCache = new Map();
  let limit = 40;

  const md = (id, text) => {
    const hit = mdCache.get(id);
    if (hit && hit.text === text) return hit.html;
    const html = renderMarkdown(text);
    mdCache.set(id, { text, html });
    return html;
  };

  function receipts(list) {
    const counts = new Map();
    for (const t of list) counts.set(receiptLabel(t), (counts.get(receiptLabel(t)) || 0) + 1);
    const text = [...counts].map(([label, n]) => (n > 1 ? label + " \u00d7" + n : label)).join(" \u00b7 ");
    const busy = list.some(live);
    const err = list.some((t) => t.status === "error" || t.status === "failed");
    return '<p class="as-receipt' + (busy ? " is-live" : "") + (err ? " is-err" : "") + '"><i></i><span>' + esc(text) + "</span></p>";
  }

  function assistantHtml(msg, app, info) {
    const tools = new Map((msg.tools || []).map((t) => [t.id, t]));
    const parts = [];
    const segs = Array.isArray(msg.segments) && msg.segments.length ? msg.segments : [{ type: "content", text: msg.content || "" }, ...(msg.tools || []).map((t) => ({ type: "tool", id: t.id }))];
    let pending = [];
    const flush = () => {
      if (pending.length) parts.push(receipts(pending));
      pending = [];
    };
    let n = 0;
    for (const seg of segs) {
      if (seg.type === "content" && String(seg.text || "").trim()) {
        flush();
        parts.push('<div class="as-b as-md">' + md(msg.id + ":" + n++, seg.text) + "</div>");
      } else if (seg.type === "tool") {
        const t = tools.get(seg.id);
        if (!t) continue;
        const ask = askOf(t);
        const prop = !ask && proposalOf(t);
        if (ask) {
          flush();
          const open = info.pending && info.pending.id === ask.id;
          ctx.register("q:" + ask.id, { question: ask });
          parts.push(threadQuestion(ask, { answered: !open, choice: open ? "" : info.replyAfter, chatTitle: ctx.chatTitle(ask.chat) }));
        } else if (prop) {
          flush();
          ctx.register("p:" + prop.id, { proposal: prop });
          parts.push(threadProposal(prop, app.settled[prop.id]));
        } else pending.push(t);
      }
    }
    flush();
    const run = app.model.thread && app.model.thread.run;
    const streaming = run && run.message_id === msg.id;
    if (streaming && !parts.some((p) => p.includes("as-md"))) parts.push('<div class="as-b is-typing" aria-label="Writing"><span></span><span></span><span></span></div>');
    if (msg.error && !streaming) parts.push('<p class="as-receipt is-err"><i></i><span>' + esc(String(msg.error).slice(0, 200)) + "</span></p>");
    return parts.join("");
  }

  function rows(app) {
    const t = app.model.thread;
    const msgs = (t && t.messages) || [];
    const out = [];
    const marks = app.briefMarks.slice();
    const pendingQ = pendingQuestion(msgs);
    const markAt = (after) => {
      while (marks.length && marks[0].after === after) {
        const m = marks.shift();
        out.push({ id: "brief:" + m.at.getTime(), html: '<div class="as-b is-brief" data-act="expand" role="button" tabindex="0" aria-expanded="false"><span class="as-blabel">Brief \u00b7 ' + esc(hm(m.at)) + '</span><div class="as-btx as-md">' + m.html + "</div></div>", brief: true });
      }
    };
    markAt(null);
    msgs.forEach((msg, i) => {
      if (isUserTurn(msg)) out.push({ id: msg.id, html: '<div class="as-b is-me">' + esc(msg.content || "") + "</div>", me: true });
      else if (msg.role === "assistant") {
        let replyAfter = "";
        const next = msgs.slice(i + 1).find(isUserTurn);
        if (next) replyAfter = String(next.content || "");
        const html = assistantHtml(msg, app, { pending: pendingQ, replyAfter });
        if (html) out.push({ id: msg.id, html });
      }
      markAt(msg.id);
    });
    while (marks.length) markAt(marks[0].after);
    for (const p of app.pending) {
      out.push({ id: "send:" + p.cid, html: '<div class="as-b is-me' + (p.failed ? " is-failed" : "") + '">' + esc(p.text) + "</div>" +
        (p.failed ? '<p class="as-receipt is-err is-me"><span>' + esc(p.failed) + '</span><button type="button" class="as-retry" data-act="retry" data-cid="' + esc(p.cid) + '">Retry</button></p>' : ""), me: true });
    }
    return out;
  }

  function paint(app, { stick = false } = {}) {
    const near = el.scrollHeight - el.scrollTop - el.clientHeight < 120;
    const scroller = el.closest("[data-scroll]");
    const nearPage = scroller ? scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 120 : near;
    const all = rows(app);
    const shown = all.slice(-limit);
    const keep = new Set(shown.map((r) => r.id));
    for (const [id, node] of nodes) if (!keep.has(id)) { node.el.remove(); nodes.delete(id); }
    let more = el.querySelector(".as-more");
    if (all.length > shown.length) {
      if (!more) {
        more = document.createElement("button");
        more.type = "button";
        more.className = "as-more";
        more.dataset.act = "earlier";
        more.textContent = "Show earlier";
        el.prepend(more);
      }
    } else if (more) more.remove();
    let prev = more || null;
    for (const r of shown) {
      let node = nodes.get(r.id);
      if (!node) {
        const div = document.createElement("div");
        div.className = "as-msg" + (r.me ? " is-me" : "") + (r.brief ? " is-briefrow" : "");
        div.dataset.id = r.id;
        node = { el: div, html: "" };
        nodes.set(r.id, node);
      }
      if (node.html !== r.html) {
        node.el.innerHTML = r.html;
        node.html = r.html;
      }
      const want = prev ? prev.nextSibling : el.firstChild;
      if (want !== node.el) el.insertBefore(node.el, want);
      prev = node.el;
    }
    const empty = !shown.length;
    el.classList.toggle("is-empty", empty);
    if (scroller && el.offsetParent && (stick || nearPage)) scroller.scrollTop = scroller.scrollHeight;
  }

  return {
    paint,
    earlier(app) {
      limit += 40;
      const scroller = el.closest("[data-scroll]");
      const from = scroller.scrollHeight - scroller.scrollTop;
      paint(app);
      scroller.scrollTop = scroller.scrollHeight - from;
    },
    lastMe() {
      const list = el.querySelectorAll(".as-msg.is-me .as-b");
      return list[list.length - 1] || null;
    },
    lastBrief() {
      const list = el.querySelectorAll(".as-b.is-brief");
      return list[list.length - 1] || null;
    },
  };
}
