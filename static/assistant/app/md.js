// The assistant's replies, briefs and reports share chat's DOM-free parser.
import { linkMisleads, parseBlocks, parseInline } from "../../chat/markdown.js";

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
  // Only chat's artifact routes are safe relative links.
  if (h === "/artifacts" || /^\/a\/[A-Za-z0-9_-]+(?:\/(?:content|download))?$/.test(h)) return { kind: "web", href: h };
  if (!/^(?:https?:\/\/|mailto:)[^\s\x00-\x1f\x7f\\<>"]+$/i.test(h)) return null;
  try {
    const url = new URL(h);
    return url.username || url.password ? null : { kind: "web", href: h };
  } catch { return null; }
}

function link(target, label) {
  if (!target) return label;
  if (target.kind === "chat") return `<a class="as-link" href="${esc(chatUrl(target.id))}" data-chat="${esc(target.id)}">${label || esc(target.id)}</a>`;
  const extra = /^mailto:/i.test(target.href) ? "" : ' target="_blank" rel="noopener noreferrer"';
  return `<a class="as-link" href="${esc(target.href)}"${extra}>${label || esc(target.href)}</a>`;
}

function inline(nodes, inLink = false) {
  let out = "";
  for (const n of nodes) {
    if (n.t === "text") out += esc(n.v);
    else if (n.t === "br") out += "<br>";
    else if (n.t === "code") out += `<code>${esc(n.v)}</code>`;
    else if (n.t === "em" || n.t === "strong" || n.t === "del") out += `<${n.t}>${inline(n.c, inLink)}</${n.t}>`;
    else if (n.t === "link") out += link(linkTarget(n.href), inline(n.c, true));
    else if (n.t === "autolink") out += link(linkTarget(n.href), esc(n.label));
    else if (n.t === "image") {
      // Never fetch a remote image. Link to its source unless it already labels a link.
      const target = !inLink && /^https?:/i.test(n.href) && linkTarget(n.href);
      out += link(target, esc(n.alt));
    }
  }
  return out;
}

const prose = (text) => inline(parseInline(text));

// Chat aliases not already registered by the bundled highlight.js.
const ALIASES = { py3: "python", python3: "python", node: "javascript", postgres: "sql", postgresql: "sql", sqlite: "sql", udiff: "diff" };

function fence(t) {
  const label = esc(t.label || "code");
  const name = t.lang.toLowerCase();
  const language = Object.hasOwn(ALIASES, name) ? ALIASES[name] : name;
  // Leave open (streaming) and oversized fences as escaped text, as in chat.
  const lang = t.closed && t.text && t.text.length <= 100000 && /^[a-z][\w+#-]*$/.test(language)
    ? ` data-as-lang="${esc(language)}"` : "";
  return '<div class="as-code" dir="ltr"><div class="as-code-head">' +
    `<span title="${label}">${label}</span><button type="button" data-copy-code title="Copy code" aria-live="polite">Copy</button></div>` +
    `<pre tabindex="0"><code${lang}>${esc(t.text)}</code></pre></div>`;
}

function list(t) {
  const tag = t.ordered ? "ol" : "ul";
  const start = t.ordered && t.start !== 1 ? ` start="${t.start}"` : "";
  const items = t.items.map((item) => {
    const box = item.task == null ? "" : `<span class="as-task${item.task ? " is-done" : ""}" role="checkbox" aria-label="Task" aria-checked="${item.task}" aria-disabled="true"></span>`;
    return `<li>${box}${blocks(item.children)}</li>`;
  });
  return `<${tag}${start}${t.loose ? "" : ' class="is-tight"'}>${items.join("")}</${tag}>`;
}

function table(t) {
  // A short row gets empty cells; a long one cannot add columns to the header.
  const row = (tag, cells) => "<tr>" + t.head.map((_, i) => {
    const align = t.align[i] ? ` style="text-align:${t.align[i]}"` : "";
    return `<${tag}${align}>${prose(cells[i])}</${tag}>`;
  }).join("") + "</tr>";
  return `<div class="as-table" tabindex="0"><table><thead>${row("th", t.head)}</thead><tbody>${t.rows.map((cells) => row("td", cells)).join("")}</tbody></table></div>`;
}

function blocks(tokens) {
  let out = "";
  for (const t of tokens) {
    if (t.type === "paragraph") out += `<p>${prose(t.text)}</p>`;
    else if (t.type === "heading") out += `<h${t.level}>${prose(t.text)}</h${t.level}>`;
    else if (t.type === "code") out += fence(t);
    else if (t.type === "hr") out += "<hr>";
    else if (t.type === "quote") {
      const label = t.alert && t.alert[0].toUpperCase() + t.alert.slice(1);
      out += label ? `<blockquote class="as-alert is-${esc(t.alert)}"><strong>${esc(label)}</strong>${blocks(t.children)}</blockquote>`
        : `<blockquote>${blocks(t.children)}</blockquote>`;
    } else if (t.type === "details") out += `<details${t.open ? " open" : ""}><summary>${prose(t.summary || "Details")}</summary>${blocks(t.children)}</details>`;
    else if (t.type === "list") out += list(t);
    else if (t.type === "table") out += table(t);
  }
  return out;
}

export function renderMarkdown(src) {
  return blocks(parseBlocks(String(src || "")));
}

// The transcript and Activity replace their contents as work arrives. Only start
// chat's highlight worker when a named fence lands, and keep plain code on failure.
function watchCode(root) {
  const jobs = new Map();
  const observer = new MutationObserver((changes) => {
    for (const { target, addedNodes } of changes) {
      if (target.localName === "code") continue; // The worker's own spans.
      for (const node of addedNodes) if (node.isConnected && node.nodeType === Node.ELEMENT_NODE) fill(node);
    }
  });
  let worker, idle, id = 0;
  function stop() {
    worker?.terminate();
    worker = null;
    jobs.clear();
  }
  function failed() {
    observer.disconnect();
    stop();
  }
  function fill(node) {
    const codes = node.querySelectorAll(".as-md code[data-as-lang]");
    if (!codes.length) return;
    clearTimeout(idle);
    if (!worker) {
      try {
        worker = new Worker(new URL("../../chat/highlight-worker.js", import.meta.url));
        worker.onerror = worker.onmessageerror = failed;
        worker.onmessage = ({ data }) => {
          const code = jobs.get(data.id);
          jobs.delete(data.id);
          if (code?.isConnected && data.html != null) code.innerHTML = data.html;
          if (!jobs.size) idle = setTimeout(stop, 60000);
        };
        worker.postMessage({ hljs: new URL("../../vendor/highlight/highlight.min.js", import.meta.url).href });
      } catch { return failed(); }
    }
    for (const code of codes) {
      const language = code.dataset.asLang;
      delete code.dataset.asLang;
      jobs.set(++id, code);
      worker.postMessage({ id, language, source: code.textContent });
    }
  }
  observer.observe(root, { childList: true, subtree: true });
  fill(root);
}

export function wireMarkdown(root) {
  watchCode(root);
  root.addEventListener("click", async (event) => {
    const a = event.target.closest(".as-md a[target=_blank]");
    if (a && linkMisleads(a.textContent, a.href)) {
      event.preventDefault();
      if (await window.fuseConfirm(`Open this link?\n${a.href}`, { confirmLabel: "Open" })) window.open(a.href, "_blank", "noopener,noreferrer");
      return;
    }
    const btn = event.target.closest(".as-md [data-copy-code]");
    if (!btn) return;
    const code = btn.closest(".as-code").querySelector("code");
    try {
      await navigator.clipboard.writeText(code.textContent);
      btn.textContent = "Copied";
    } catch { btn.textContent = "Copy failed"; }
    clearTimeout(btn._copyTimer);
    btn._copyTimer = setTimeout(() => { btn.textContent = "Copy"; }, 1500);
  });
}

// Text for a markdown link label: escapes what would end or restyle it.
export function mdText(value) {
  return String(value ?? "").replace(/[\\\[\]()*_\x60~<>]/g, "\\$&").replace(/\s+/g, " ").trim();
}
