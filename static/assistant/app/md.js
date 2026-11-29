// Markdown for the assistant page: brief text and replies to HTML, through
// the chat's DOM-free parser (static/chat/markdown.js). Links to chats are
// written fuse:chat/<public_id> and open that chat; web links open a new tab;
// anything else stays text.
import { parseBlocks, parseInline } from "../../chat/markdown.js";

const ESC = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
export const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ESC[ch]);

export const CHAT_ID = /^[A-Za-z0-9_-]{4,64}$/;

export function chatUrl(id) {
  return "/chat?t=" + encodeURIComponent(id);
}

// Where a link may go: {kind: "chat", id} | {kind: "web", href} | null.
export function linkTarget(href) {
  const h = String(href || "").trim();
  const chat = /^fuse:chat\/([^/?#\s]+)$/i.exec(h);
  if (chat) return CHAT_ID.test(chat[1]) ? { kind: "chat", id: chat[1] } : null;
  if (/^(?:https?:\/\/|mailto:)\S+$/i.test(h)) return { kind: "web", href: h };
  return null;
}

function link(target, label) {
  if (!target) return label;
  if (target.kind === "chat") return '<a class="as-link" href="' + esc(chatUrl(target.id)) + '" data-chat="' + esc(target.id) + '">' + label + "</a>";
  return '<a class="as-link" href="' + esc(target.href) + '" target="_blank" rel="noopener noreferrer">' + label + "</a>";
}

function inline(nodes) {
  let out = "";
  for (const n of nodes) {
    if (n.t === "text") out += esc(n.v);
    else if (n.t === "br") out += "<br>";
    else if (n.t === "code") out += "<code>" + esc(n.v) + "</code>";
    else if (n.t === "em" || n.t === "strong" || n.t === "del") out += "<" + n.t + ">" + inline(n.c) + "</" + n.t + ">";
    else if (n.t === "link") out += link(linkTarget(n.href), inline(n.c));
    else if (n.t === "autolink") out += link(linkTarget(n.href), esc(n.label));
    else if (n.t === "image") out += esc(n.alt || "");
  }
  return out;
}

function blocks(tokens) {
  let out = "";
  for (const t of tokens) {
    if (t.type === "paragraph") out += "<p>" + inline(parseInline(t.text)) + "</p>";
    else if (t.type === "heading") out += t.level <= 2 ? "<h3>" + inline(parseInline(t.text)) + "</h3>" : "<h4>" + inline(parseInline(t.text)) + "</h4>";
    else if (t.type === "code") out += "<pre><code>" + esc(t.text) + "</code></pre>";
    else if (t.type === "hr") out += "<hr>";
    else if (t.type === "quote") out += '<blockquote' + (t.alert ? ' class="is-' + esc(t.alert) + '"' : "") + ">" + blocks(t.children) + "</blockquote>";
    else if (t.type === "details") out += "<details" + (t.open ? " open" : "") + "><summary>" + inline(parseInline(t.summary || "Details")) + "</summary>" + blocks(t.children) + "</details>";
    else if (t.type === "list") {
      const tag = t.ordered ? "ol" : "ul";
      const start = t.ordered && t.start > 1 ? ' start="' + Number(t.start) + '"' : "";
      out += "<" + tag + start + (t.loose ? "" : ' class="is-tight"') + ">" + t.items.map((item) =>
        "<li>" + (item.task == null ? "" : '<span class="as-task' + (item.task ? " is-done" : "") + '" aria-hidden="true"></span>') + blocks(item.children) + "</li>").join("") + "</" + tag + ">";
    } else if (t.type === "table") {
      const cell = (tag, text, i) => "<" + tag + (t.align[i] ? ' style="text-align:' + t.align[i] + '"' : "") + ">" + inline(parseInline(text)) + "</" + tag + ">";
      out += '<div class="as-table"><table><thead><tr>' + t.head.map((c, i) => cell("th", c, i)).join("") + "</tr></thead><tbody>" +
        t.rows.map((row) => "<tr>" + row.map((c, i) => cell("td", c, i)).join("") + "</tr>").join("") + "</tbody></table></div>";
    }
  }
  return out;
}

export function renderMarkdown(src) {
  return blocks(parseBlocks(String(src || "")));
}

// Text for a markdown link label: escapes what would end or restyle it.
export function mdText(value) {
  return String(value ?? "").replace(/[\\\[\]()*_\x60~<>]/g, "\\$&").replace(/\s+/g, " ").trim();
}
