// Markup for the page's cards: waiting cards (board items and the thread's
// question and proposals) and the rows of work in motion. Behaviour
// is wired by main.js through data-act hooks.
import { askOf, cardActions, clip, itemKey, itemTitle, KINDS, PROPOSAL_ACTIONS, proposalItem, relTime, traceResults } from "./state.js";
import { CHAT_ID, chatUrl, esc, renderMarkdown } from "./md.js";

const svg = (body, size = 20) => '<svg viewBox="0 0 24 24" width="' + size + '" height="' + size + '" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + "</svg>";
export const ICONS = {
  activity: svg('<path d="M2 12h5l3-8 4 16 3-8h5"/>', 18),
  send: svg('<path d="M12 20V4m-7 7 7-7 7 7"/>'),
  chats: svg('<path d="M5 5h14a1.5 1.5 0 0 1 1.5 1.5v8.5a1.5 1.5 0 0 1-1.5 1.5h-8.5L6 20v-3.5H5A1.5 1.5 0 0 1 3.5 15V6.5A1.5 1.5 0 0 1 5 5Z"/>', 18),
  settings: svg('<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>', 18),
  stop: '<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2.5"/></svg>',
  open: svg('<path d="M7 17 17 7M9 7h8v8"/>', 18),
  later: svg('<circle cx="12" cy="12" r="8"/><path d="M12 8v4.5l3 2"/>', 18),
  check: svg('<path d="m5 12.5 4.2 4.2L19 7"/>', 18),
  x: svg('<path d="M6 6l12 12M18 6 6 18"/>', 18),
  back: svg('<path d="M15 5 8 12l7 7"/>', 22),
  next: svg('<path d="m9 5 7 7-7 7"/>', 18),
  dice: svg('<rect x="4" y="4" width="16" height="16" rx="4"/><circle cx="9" cy="9" r=".6" fill="currentColor"/><circle cx="15" cy="15" r=".6" fill="currentColor"/><circle cx="15" cy="9" r=".6" fill="currentColor"/><circle cx="9" cy="15" r=".6" fill="currentColor"/>', 20),
};

function source(item, now, priority) {
  const k = KINDS[item.kind] || { label: item.kind, tone: "info" };
  // A chat's question names its chat; the assistant's own needs no place.
  const where = item.fromChat ? [item.project && item.project.name, itemTitle(item)].filter(Boolean).join(" \u00b7 ")
    : item.kind === "question" || item.kind === "proposal" ? "" : item.project ? item.project.name : "";
  const at = item.at ? relTime(item.at, now) : "";
  return '<div class="as-src"><i class="as-dot is-' + k.tone + '"></i><span>' + esc([priority, k.label, where].filter(Boolean).join(" \u00b7 ")) + "</span>" +
    (at ? '<time datetime="' + esc(item.at) + '">' + esc(at) + "</time>" : "") + "</div>";
}

function headline(item) {
  const t = esc(itemTitle(item));
  const d = esc(item.detail || "");
  switch (item.kind) {
    case "ask": return '<p class="as-ct">' + t + ' wants to run</p>' + (d ? '<code class="as-cmd">' + d + "</code>" : "");
    case "failed": {
      const cut = (item.actions || []).includes("resume");
      const why = d && item.detail !== "Interrupted" && item.detail !== "Failed" ? '<p class="as-cd is-clamp">' + d + "</p>" : "";
      return '<p class="as-ct">' + t + (cut ? " was interrupted" : " failed") + "</p>" + why;
    }
    case "schedule": return '<p class="as-ct">Schedule ' + t + " failed</p>" + (d ? '<p class="as-cd">' + d + "</p>" : "");
    case "unread": return '<p class="as-ct">' + t + " finished</p>";
    case "held": return '<p class="as-ct">' + t + '</p><p class="as-cd">' + d + "</p>";
    case "notice": return '<p class="as-ct">' + t + "</p>" + (d ? '<p class="as-cd is-clamp">' + d + "</p>" : "");
    case "question": return '<p class="as-ct is-big">' + (item.fromChat ? esc(item.question.question) : t) + "</p>";
    case "proposal": return '<p class="as-ct is-big">' + t + "</p>";
    default: return '<p class="as-ct">' + t + "</p>" + (d ? '<p class="as-cd">' + d + "</p>" : "");
  }
}

function button(a, key) {
  const cls = "as-act" + (a.tone === "pri" ? " is-pri" : "") + (a.hold ? " is-hold" : "");
  const label = a.hold ? "Hold to " + a.label.toLowerCase() : a.label;
  return '<button type="button" class="' + cls + '" data-act="' + a.id + '" data-key="' + esc(key) + '"' + (a.hold ? ' data-hold' : "") +
    ' aria-label="' + esc(label) + '"><span>' + esc(a.hold ? "Hold to " + a.label.toLowerCase() : a.label) + "</span></button>";
}

function openLink(item, cls, inner) {
  return item.public_id ? '<a class="' + cls + '" href="' + esc(chatUrl(item.public_id)) + '" data-act="open" data-key="' + esc(itemKey(item)) + '">' + inner + "</a>" : "";
}

// The question card's buttons: one per option. A chat's answers fill that
// chat's composer (act "fill"); the assistant's own go to its thread.
function questionActs(q, key, { answered, choice, act = "answer" } = {}) {
  if (answered) return '<p class="as-answer">' + ICONS.check + "<span>" + esc(choice ? "You said: " + clip(choice, 60) : "Answered") + "</span></p>";
  return '<div class="as-acts is-options">' + q.options.map((o, i) =>
    '<button type="button" class="as-act' + (i === 0 ? " is-pri" : "") + '" data-act="' + act + '" data-key="' + esc(key) + '" data-say="' + esc(o) + '"><span>' + esc(o) + "</span></button>").join("") + "</div>";
}

function proposalActs(p, key, settled) {
  if (settled && settled.state === "dismissed") return '<p class="as-answer is-muted">' + ICONS.x + "<span>" + esc(settled.text || "Dismissed") + "</span></p>";
  if (settled && settled.state === "done") return '<p class="as-answer is-ok">' + ICONS.check + "<span>" + esc(settled.text || "Done") + "</span></p>";
  if (settled && settled.state === "busy") return '<p class="as-answer is-muted"><span class="as-spin"></span><span>Working on it\u2026</span></p>';
  const failed = settled && settled.state === "failed" ? '<p class="as-answer is-err">' + esc(settled.text || "That did not work.") + "</p>" : "";
  const hold = ["stop_run", "archive_chat", "archive_project", "set_machine_enabled"].includes(p.action);
  return failed + '<div class="as-acts">' + button({ id: "confirm", label: "Confirm", tone: "pri", hold }, key) + button({ id: "dismiss-proposal", label: "Dismiss" }, key) + "</div>";
}

// A waiting card in an overview panel: its own actions on the left, then
// Open (when it has a chat and no Open of its own) and Later on the right,
// all of them plain buttons that read the same with a mouse and a finger.
export function waitingCard(item, { now, settled, priority } = {}) {
  const key = itemKey(item);
  let acts;
  if (item.kind === "question" && item.fromChat) {
    acts = questionActs(item.question, key, { act: "fill" }) + '<div class="as-acts"><span class="as-acts-end">' +
      openLink(item, "as-act is-ghost", ICONS.open + "<span>Open</span>") +
      '<button type="button" class="as-act is-ghost" data-act="later" data-key="' + esc(key) + '">' + ICONS.later + "<span>Later</span></button>" +
      '<button type="button" class="as-act is-ghost" data-act="dismiss" data-key="' + esc(key) + '">' + ICONS.x + "<span>Dismiss</span></button></span></div>";
  } else if (item.kind === "question") acts = questionActs(item.question, key);
  else if (item.kind === "proposal") {
    const p = item.proposal;
    const fields = Object.entries(p.args).filter(([name, value]) => value != null && !["target", "chats", "revision"].includes(name));
    const preview = fields.map(([name, value]) => name === "text" ? "\n" + value : name.replaceAll("_", " ") + ": " + value).join("\n");
    acts = '<pre class="as-args" dir="auto">' + esc(preview) + "</pre>" +
      sourceChat(p.args.chat) + proposalActs(p, key, settled?.[p.id]);
  } else {
    const list = cardActions(item);
    const own = list.map((a) => a.id === "open" ? openLink(item, "as-act is-pri", "<span>" + esc(a.label) + "</span>") : button(a, key)).join("");
    const open = list.some((a) => a.id === "open") ? "" : openLink(item, "as-act is-ghost", ICONS.open + "<span>Open</span>");
    acts = '<div class="as-acts">' + own + '<span class="as-acts-end">' + open +
      '<button type="button" class="as-act is-ghost" data-act="later" data-key="' + esc(key) + '">' + ICONS.later + "<span>Later</span></button></span></div>";
  }
  return '<div class="as-row" data-key="' + esc(key) + '">' +
    '<article class="as-card is-' + esc(item.kind) + '" data-key="' + esc(key) + '" aria-label="' + esc(itemTitle(item)) + '">' +
    source(item, now, priority) + headline(item) + acts + "</article></div>";
}

function sourceChat(id) {
  if (typeof id !== "string" || !CHAT_ID.test(id)) return "";
  return '<a class="as-origin" href="' + esc(chatUrl(id)) + '">Open chat ' + ICONS.open + "</a>";
}

export function messageBody(msg, { pending, settled, items }) {
  if (msg.role === "user") return '<div class="as-bubble" dir="auto">' + esc(msg.content) + "</div>";
  let html = msg.content ? '<div class="as-md" dir="auto">' + renderMarkdown(msg.content) + "</div>" : "";
  for (const tool of msg.tools || []) {
    const q = askOf(tool);
    if (q) {
      const answered = pending?.messageId !== msg.id || pending?.id !== q.id;
      html += '<div class="as-card"><p class="as-ct">' + esc(q.question) + '</p>' + sourceChat(q.chat) +
        questionActs(q, q.id, { answered }) + '</div>';
    }
    const results = traceResults(tool);
    if (PROPOSAL_ACTIONS.includes(tool.name) && !results.proposals.length) {
      if (tool.status === "done" && tool.preview) results.receipts.push(tool.preview);
      if (tool.error) html += '<p class="as-answer is-err">' + esc(tool.error) + '</p>';
    }
    for (const image of results.images) {
      const url = esc(image.url), title = esc(image.title || "Image");
      html += '<figure class="as-image"><a href="' + url + '" target="_blank" rel="noopener"><img loading="lazy" src="' + url + '" alt="' + title + '"></a>' +
        '<figcaption>' + title + sourceChat(image.chat) + '</figcaption></figure>';
    }
    for (const text of results.receipts) html += '<p class="as-answer is-ok">' + ICONS.check + '<span>' + esc(text) + '</span></p>';
    for (const proposal of results.proposals) {
      const item = proposalItem(proposal);
      items.set(itemKey(item), { item });
      html += waitingCard(item, { settled });
    }
  }
  if (msg.error) html += '<p class="as-answer is-err">' + esc(msg.error) + '</p>';
  return html;
}

export function workRow(item, now) {
  const k = KINDS[item.kind] || { tone: "info", label: item.kind };
  const label = esc(itemTitle(item));
  const meta = esc(item.detail ? clip(item.detail, 48) : k.label);
  const body = '<i class="as-dot is-' + k.tone + '"></i><span class="as-dr-t"><b>' + label + "</b><small>" + meta + "</small></span>" +
    (item.at ? '<time datetime="' + esc(item.at) + '">' + esc(relTime(item.at, now).replace(" ago", "")) + "</time>" : "");
  // Rows without Stop keep its place, so the times line up.
  const stop = (item.actions || []).includes("stop")
    ? '<button type="button" class="as-mini is-hold" data-act="stop" data-key="' + esc(itemKey(item)) + '" data-hold aria-label="Hold to stop">' + ICONS.stop + "</button>" : '<span class="as-mini" aria-hidden="true"></span>';
  return '<div class="as-dr">' + (item.public_id ? '<a class="as-dr-l" href="' + esc(chatUrl(item.public_id)) + '">' + body + "</a>" : '<div class="as-dr-l">' + body + "</div>") + stop + "</div>";
}
