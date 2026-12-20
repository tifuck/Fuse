// The conversation and Activity share the same decisions and actions.
import { actionLabel, askOf, callDetails, cardActions, clip, errorItem, itemKey, itemTitle, KINDS, PROPOSAL_ACTIONS, proposalItem, questionItem, relTime, traceResults } from "./state.js";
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
  dice: svg('<rect x="4" y="4" width="16" height="16" rx="4"/><circle cx="9" cy="9" r=".6" fill="currentColor"/><circle cx="15" cy="15" r=".6" fill="currentColor"/><circle cx="9" cy="15" r=".6" fill="currentColor"/><circle cx="15" cy="9" r=".6" fill="currentColor"/>', 20),
};

function source(item, now, priority) {
  if (!priority) return "";
  const k = KINDS[item.kind] || { tone: "info" };
  const where = [priority, item.project?.name, item.fromChat && itemTitle(item)].filter(Boolean).join(" · ");
  const at = item.at ? relTime(item.at, now) : "";
  return '<div class="as-src"><i class="as-dot is-' + k.tone + '"></i><span>' + esc(where) + "</span>" +
    (at ? '<time datetime="' + esc(item.at) + '">' + esc(at) + "</time>" : "") + "</div>";
}

function headline(item) {
  const t = esc(itemTitle(item));
  const d = esc(item.detail || "");
  switch (item.kind) {
    case "ask": return '<p class="as-ct">' + t + ' wants to run</p>' + (d ? '<code class="as-cmd">' + d + "</code>" : "");
    case "failed": {
      const cut = (item.actions || []).includes("resume");
      const why = d && (item.own || !["Interrupted", "Failed"].includes(item.detail)) ? '<p class="as-cd">' + d + "</p>" : "";
      return '<p class="as-ct">' + t + (cut ? " was interrupted" : " failed") + "</p>" + why;
    }
    case "schedule": return '<p class="as-ct">Schedule ' + t + " failed</p>" + (d ? '<p class="as-cd">' + d + "</p>" : "");
    case "unread": return '<p class="as-ct">' + t + " finished</p>";
    case "held": return '<p class="as-ct">' + t + '</p><p class="as-cd">' + d + "</p>";
    case "notice": return '<p class="as-ct">' + t + "</p>" + (d ? '<p class="as-cd is-clamp">' + d + "</p>" : "");
    case "question": return '<p class="as-ct is-big" dir="auto">' + esc(item.question.question) + "</p>";
    case "proposal": return '<p class="as-ct is-big" dir="auto">' + t + "</p>" + (d ? '<div class="as-preview" dir="auto">' + d + "</div>" : "");
    default: return '<p class="as-ct">' + t + "</p>" + (d ? '<p class="as-cd">' + d + "</p>" : "");
  }
}

function button(a, key) {
  const cls = "as-act" + (a.tone === "pri" ? " is-pri" : "") + (a.hold ? " is-hold" : "");
  const label = a.hold ? "Hold to " + a.label.toLowerCase() : a.label;
  return '<button type="button" class="' + cls + '" data-act="' + a.id + '" data-key="' + esc(key) + '"' + (a.hold ? ' data-hold' : "") +
    ' aria-label="' + esc(label) + '"><span>' + esc(label) + "</span></button>";
}

function sourceChat(id, label = "Open chat") {
  if (typeof id !== "string" || !CHAT_ID.test(id)) return "";
  return '<a class="as-act as-origin" href="' + esc(chatUrl(id)) + '">' + esc(label) + ICONS.open + "</a>";
}

function receipt(text) {
  return '<p class="as-answer is-ok">' + ICONS.check + '<span>' + esc(actionLabel(text)) + '</span></p>';
}

// A chat's options fill that chat's composer. Our own answers go to the thread.
function questionActs(item, key) {
  const act = item.fromChat ? "fill" : "answer";
  const options = item.question.options.map((o, i) =>
    '<button type="button" class="as-act' + (i === 0 ? " is-pri" : "") + '" data-act="' + act + '" data-key="' + esc(key) + '" data-say="' + esc(o) + '"><span>' + esc(o) + "</span></button>").join("");
  return options ? '<div class="as-acts is-options">' + options + "</div>" : "";
}

function proposalActs(p, key, result, open) {
  if (result?.state === "done") return '<div class="as-acts">' + receipt(result.text || "Done") + open + '</div>';
  if (result?.state === "busy") return '<p class="as-answer"><span class="as-spin"></span>Working on it…</p>';
  const failed = result?.state === "failed" ? '<p class="as-answer is-err">' + esc(actionLabel(result.text || "That did not work.")) + "</p>" : "";
  const hold = ["stop_run", "archive_chat", "archive_project", "set_machine_enabled"].includes(p.action);
  const dismiss = p.action === "dismiss_item" ? "Decline" : "Dismiss";
  return failed + '<div class="as-acts">' + button({ id: "confirm", label: "Confirm", tone: "pri", hold }, key) +
    button({ id: "dismiss-proposal", label: dismiss }, key) + open + "</div>";
}

export function waitingCard(item, { now, settled, priority, answered } = {}) {
  const key = itemKey(item);
  const result = settled?.[item.proposal?.id || item.ack];
  if (result?.state === "dismissed") {
    if (item.kind === "failed") return '<p class="as-answer">' + esc(item.detail) + '</p>';
    return '<p class="as-answer">Declined</p>';
  }
  let acts;
  if (item.proposal) acts = proposalActs(item.proposal, key, result, sourceChat(item.public_id));
  else if (answered) acts = '<div class="as-acts">' + receipt("Answered") + sourceChat(item.public_id) + '</div>';
  else {
    const options = item.question ? questionActs(item, key) : "";
    const list = item.question ? [{ id: "dismiss", label: "Dismiss" }] : cardActions(item);
    const own = list.filter((a) => a.id !== "open").map((a) => button(a, key)).join("");
    const later = !item.own && item.ack ? '<button type="button" class="as-act is-ghost" data-act="later" data-key="' + esc(key) + '">' + ICONS.later + "<span>Later</span></button>" : "";
    acts = options + '<div class="as-acts">' + own + later + sourceChat(item.public_id, list.find((a) => a.id === "open")?.label) + "</div>";
  }
  return '<div class="as-row" data-key="' + esc(key) + '">' +
    '<article class="as-card is-' + esc(item.kind) + '" data-key="' + esc(key) + '" aria-label="' + esc(itemTitle(item)) + '">' +
    source(item, now, priority) + headline(item) + acts + "</article></div>";
}

function callLine({ name, status, ms }) {
  return '<div class="as-call-line"><b>' + esc(name) + '</b><span>' + esc(status) + '</span>' +
    (Number.isFinite(ms) && ms >= 0 ? '<span>' + Math.round(ms) + ' ms</span>' : '') + '</div>';
}

function debugCalls(tools) {
  return '<details class="as-debug"><summary>Call details (' + tools.length + ')</summary>' + tools.map((tool) => {
    const call = callDetails(tool);
    return '<div class="as-call">' + callLine(call) +
      (call.issue ? '<p class="as-answer is-err">' + esc(call.issue) + '</p>' : '') +
      (call.code ? '<pre><code>' + esc(call.code) + '</code></pre>' : '') +
      (call.sources.length ? '<p>Sources: ' + esc(call.sources.join(", ")) + '</p>' : '') +
      call.steps.map((step) => '<div class="as-step-call">' + callLine(step) + esc([step.source, step.detail].filter(Boolean).join(" · ")) + '</div>').join("") + '</div>';
  }).join("") + '</details>';
}

export function messageBody(msg, { pending, settled, items, debug }) {
  if (msg.role === "user") return '<div class="as-bubble" dir="auto">' + esc(msg.content) + "</div>";
  let html = msg.content ? '<div class="as-md" dir="auto">' + renderMarkdown(msg.content) + "</div>" : "";
  function decision(item, answered = false) {
    // Don't flash a previously declined decision while receipts are loading.
    if (!settled) return;
    items.set(itemKey(item), { item });
    html += waitingCard(item, { settled, answered });
  }
  for (const tool of msg.tools || []) {
    const q = askOf(tool);
    if (q) decision(questionItem(q, msg.id), pending?.messageId !== msg.id || pending?.id !== q.id);
    const results = traceResults(tool);
    if (PROPOSAL_ACTIONS.includes(tool.name) && !results.proposals.length) {
      if (tool.status === "done" && tool.preview && !tool.output) results.receipts.push(tool.preview);
      if (tool.error) html += '<p class="as-answer is-err">' + esc(callDetails(tool).issue) + '</p>';
    }
    for (const image of results.images) {
      const url = esc(image.url), title = esc(image.title || "Image");
      html += '<figure class="as-image"><a href="' + url + '" target="_blank" rel="noopener"><img loading="lazy" src="' + url + '" alt="' + title + '"></a>' +
        '<figcaption>' + title + sourceChat(image.chat) + '</figcaption></figure>';
    }
    for (const text of results.receipts) html += receipt(text);
    for (const proposal of results.proposals) decision(proposalItem(proposal));
  }
  if (msg.error) decision(errorItem(msg));
  if (debug && msg.tools?.length) html += debugCalls(msg.tools);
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
