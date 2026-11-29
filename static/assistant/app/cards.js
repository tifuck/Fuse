// Markup for the page's cards: waiting cards (board items and the thread's
// question and proposals), the moving strip, and the desk's rows. Behaviour
// is wired by main.js through data-act hooks.
import { cardActions, clip, itemKey, itemTitle, KINDS, relTime } from "./state.js";
import { chatUrl, esc } from "./md.js";

const svg = (body, size = 20) => '<svg viewBox="0 0 24 24" width="' + size + '" height="' + size + '" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + "</svg>";
export const ICONS = {
  chats: svg('<rect x="3.5" y="5" width="17" height="14" rx="2.5"/><path d="M9.5 5v14"/>', 18),
  more: '<svg viewBox="0 0 24 24" width="22" height="22" fill="currentColor" aria-hidden="true"><circle cx="5.5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="18.5" cy="12" r="1.8"/></svg>',
  mic: svg('<rect x="9" y="3" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5V21"/>', 22),
  send: svg('<path d="M12 19V5M6 11l6-6 6 6"/>', 22),
  stop: '<svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2.5"/></svg>',
  open: svg('<path d="M7 17 17 7M9 7h8v8"/>', 18),
  later: svg('<circle cx="12" cy="12" r="8"/><path d="M12 8v4.5l3 2"/>', 18),
  check: svg('<path d="m5 12.5 4.2 4.2L19 7"/>', 18),
  x: svg('<path d="M6 6l12 12M18 6 6 18"/>', 18),
  back: svg('<path d="M15 5 8 12l7 7"/>', 22),
  next: svg('<path d="m9 5 7 7-7 7"/>', 18),
  dice: svg('<rect x="4" y="4" width="16" height="16" rx="4"/><circle cx="9" cy="9" r=".6" fill="currentColor"/><circle cx="15" cy="15" r=".6" fill="currentColor"/><circle cx="15" cy="9" r=".6" fill="currentColor"/><circle cx="9" cy="15" r=".6" fill="currentColor"/>', 20),
  reply: svg('<path d="M10 8 5 12.5l5 4.5M5.5 12.5H14a5 5 0 0 1 5 5v1"/>', 18),
};

function source(item, now) {
  const k = KINDS[item.kind] || { label: item.kind, tone: "info" };
  const where = item.kind === "question" || item.kind === "proposal" ? "" : item.project ? item.project.name : "";
  const at = item.at ? relTime(item.at, now) : "";
  return '<div class="as-src"><i class="as-dot is-' + k.tone + '"></i><span>' + esc([where, k.label].filter(Boolean).join(" \u00b7 ")) + "</span>" +
    (at ? '<time datetime="' + esc(item.at) + '">' + esc(at) + "</time>" : "") + "</div>";
}

function headline(item) {
  const t = esc(itemTitle(item));
  const d = esc(item.detail || "");
  switch (item.kind) {
    case "ask": return '<p class="as-ct">' + t + ' wants to run</p>' + (d ? '<code class="as-cmd">' + d + "</code>" : "");
    case "failed": return '<p class="as-ct">' + t + (item.detail === "Interrupted" ? " was interrupted" : " failed") + "</p>";
    case "schedule": return '<p class="as-ct">Schedule ' + t + " failed</p>" + (d ? '<p class="as-cd">' + d + "</p>" : "");
    case "unread": return '<p class="as-ct">' + t + " finished</p>";
    case "held": return '<p class="as-ct">' + t + '</p><p class="as-cd">' + d + "</p>";
    case "notice": return '<p class="as-ct">' + t + "</p>" + (d ? '<p class="as-cd is-clamp">' + d + "</p>" : "");
    case "question":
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

// The question card's buttons: one per option, then Reply.
function questionActs(q, key, { answered, choice } = {}) {
  if (answered) return '<p class="as-answer">' + ICONS.check + "<span>" + esc(choice ? "You said: " + clip(choice, 60) : "Answered") + "</span></p>";
  return '<div class="as-acts is-options">' + q.options.map((o, i) =>
    '<button type="button" class="as-act' + (i === 0 ? " is-pri" : "") + '" data-act="answer" data-key="' + esc(key) + '" data-say="' + esc(o) + '"><span>' + esc(o) + "</span></button>").join("") +
    '<button type="button" class="as-act is-ghost" data-act="reply" data-key="' + esc(key) + '">' + ICONS.reply + "<span>Reply</span></button></div>";
}

function proposalActs(p, key, settled) {
  if (settled && settled.state === "dismissed") return '<p class="as-answer is-muted">' + ICONS.x + "<span>Dismissed</span></p>";
  if (settled && settled.state === "done") return '<p class="as-answer is-ok">' + ICONS.check + "<span>" + esc(settled.text || "Done") + "</span></p>";
  if (settled && settled.state === "busy") return '<p class="as-answer is-muted"><span class="as-spin"></span><span>Working on it\u2026</span></p>';
  const failed = settled && settled.state === "failed" ? '<p class="as-answer is-err">' + esc(settled.text || "That did not work.") + "</p>" : "";
  const hold = p.action === "stop_run";
  return failed + '<div class="as-acts">' + button({ id: "confirm", label: "Confirm", tone: "pri", hold }, key) + button({ id: "dismiss-proposal", label: "Dismiss" }, key) + "</div>";
}

// A waiting card in the brief (swipe for Open and Later) or on the desk
// (compact; Open and Later as small buttons).
export function waitingCard(item, { now, compact = false, settled } = {}) {
  const key = itemKey(item);
  let acts;
  if (item.kind === "question") acts = questionActs(item.question, key);
  else if (item.kind === "proposal") acts = proposalActs(item.proposal, key, settled && settled[item.proposal.id]);
  else {
    const list = cardActions(item);
    acts = list.length ? '<div class="as-acts">' + list.map((a) => a.id === "open" ? openLink(item, "as-act is-pri", "<span>" + esc(a.label) + "</span>") : button(a, key)).join("") + "</div>" : "";
  }
  const corner = '<div class="as-corner">' + openLink(item, "as-mini", ICONS.open + '<span class="visually-hidden">Open</span>') +
    (item.kind === "question" || item.kind === "proposal" ? "" : '<button type="button" class="as-mini" data-act="later" data-key="' + esc(key) + '" title="Later" aria-label="Later">' + ICONS.later + "</button>") + "</div>";
  const tray = compact || item.kind === "question" || item.kind === "proposal" ? "" : '<div class="as-tray">' +
    '<button type="button" data-act="later" data-key="' + esc(key) + '" tabindex="-1">' + ICONS.later + "<span>Later</span></button>" +
    (item.public_id ? '<a href="' + esc(chatUrl(item.public_id)) + '" data-act="open" data-key="' + esc(key) + '" tabindex="-1">' + ICONS.open + "<span>Open</span></a>" : "") + "</div>";
  return '<div class="as-row' + (compact ? " is-compact" : "") + '" data-key="' + esc(key) + '">' + tray +
    '<article class="as-card is-' + esc(item.kind) + '" tabindex="' + (compact ? "-1" : "0") + '" data-key="' + esc(key) + '" aria-label="' + esc(itemTitle(item)) + '">' +
    source(item, now) + corner + headline(item) + acts + "</article></div>";
}

export function movingCard(item, now) {
  const k = KINDS[item.kind] || KINDS.run;
  const inner = '<b>' + esc(itemTitle(item)) + '</b><span class="as-mv-d">' + esc(item.detail || k.label) + "</span>" +
    '<span class="as-bar"><i></i></span>' + (item.at ? '<span class="as-mv-t">Started ' + esc(relTime(item.at, now)) + "</span>" : "");
  const stop = (item.actions || []).includes("stop")
    ? '<button type="button" class="as-act is-hold is-sm" data-act="stop" data-key="' + esc(itemKey(item)) + '" data-hold aria-label="Hold to stop">' + ICONS.stop + "</button>" : "";
  return '<div class="as-mv">' + (item.public_id ? '<a class="as-mv-link" href="' + esc(chatUrl(item.public_id)) + '">' + inner + "</a>" : '<div class="as-mv-link">' + inner + "</div>") + stop + "</div>";
}

export function deskRow(item, now) {
  const k = KINDS[item.kind] || { tone: "info", label: item.kind };
  const label = esc(itemTitle(item));
  const meta = esc(item.detail ? clip(item.detail, 48) : k.label);
  const body = '<i class="as-dot is-' + k.tone + '"></i><span class="as-dr-t"><b>' + label + "</b><small>" + meta + "</small></span>" +
    (item.at ? '<time datetime="' + esc(item.at) + '">' + esc(relTime(item.at, now).replace(" ago", "")) + "</time>" : "");
  const stop = (item.actions || []).includes("stop")
    ? '<button type="button" class="as-mini is-hold" data-act="stop" data-key="' + esc(itemKey(item)) + '" data-hold aria-label="Hold to stop">' + ICONS.stop + "</button>" : "";
  return '<div class="as-dr">' + (item.public_id ? '<a class="as-dr-l" href="' + esc(chatUrl(item.public_id)) + '">' + body + "</a>" : '<div class="as-dr-l">' + body + "</div>") + stop + "</div>";
}

// The question card inside the thread, where the call is.
export function threadQuestion(q, { answered, choice, chatTitle } = {}) {
  const key = "q:" + q.id;
  return '<div class="as-qcard' + (answered ? " is-answered" : "") + '" data-key="' + esc(key) + '"><span class="as-qlabel">Question' +
    (q.chat ? ' about <a class="as-link" href="' + esc(chatUrl(q.chat)) + '" data-chat="' + esc(q.chat) + '">' + esc(chatTitle || "a chat") + "</a>" : "") + "</span>" +
    '<p class="as-qtext">' + esc(q.question) + "</p>" + questionActs(q, key, { answered, choice }) + "</div>";
}

export function threadProposal(p, settled) {
  const key = "p:" + p.id;
  return '<div class="as-qcard is-proposal" data-key="' + esc(key) + '"><span class="as-qlabel">Needs your confirmation</span>' +
    '<p class="as-qtext">' + esc(p.summary) + "</p>" + proposalActs(p, key, settled) + "</div>";
}
