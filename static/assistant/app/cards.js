// The conversation and Activity share the same decisions and actions.
import { actionLabel, askOf, callDetails, cardActions, clip, errorItem, itemKey, itemTitle, KINDS, PROPOSAL_ACTIONS, proposalItem, questionItem, relTime, traceResults } from "./state.js";
import { CHAT_ID, chatUrl, esc, renderMarkdown } from "./md.js";
import { finalAnswer, summarizes } from "./workspace.js";
import { sep } from "../../chat/sep.js";

const svg = (body, size = 20) => '<svg viewBox="0 0 24 24" width="' + size + '" height="' + size + '" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + body + "</svg>";
export const ICONS = {
  search: svg('<circle cx="10.5" cy="10.5" r="7"/><path d="m16 16 5 5"/>', 18),
  history: svg('<path d="M3 11a9 9 0 1 1 2.1 7M3 5v6h6M12 7v5l3 2"/>', 18),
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
  const where = [priority, item.project?.name, item.fromChat && itemTitle(item)].filter(Boolean).join(sep());
  const at = item.at ? relTime(item.at, now) : "";
  return '<div class="as-src"><i class="as-dot is-' + k.tone + '"></i><span>' + esc(where) + "</span>" +
    (at ? '<time datetime="' + esc(item.at) + '">' + esc(at) + "</time>" : "") + "</div>";
}

const DELIVERY = { await: "Await result", background: "Background", detached: "Link only" };

function watchPreview(args, projects) {
  const project = projects.find((p) => String(p.id) === String(args.project));
  const every = args.every_minutes ?? 5;
  const cooldown = args.cooldown_minutes ?? Math.max(every, args.project ? 15 : 5);
  const fields = [
    ["Machine", args.host_alias || args.host], ["Directory", args.cwd || "~"], ["Command", args.command],
    ["Condition", args.condition], ["Pattern", args.pattern],
    ["Check every", every + " min"], ["Cooldown", cooldown + " min"],
    ["Max runs", args.max_runs ?? 1], ["Ends", args.ends_at || "No end date"],
    ["Time zone", args.timezone || "UTC"], ["Project", project?.name || args.project_name || args.project],
    ["On match", args.prompt ? "Start a scheduled worker" + (args.project ? " with project coding access" : "") : "Notify only • no worker"],
    ["Model", args.model], ["Prompt", args.prompt],
  ];
  return '<p class="as-cd">This command will run unattended.</p><dl class="as-watch">' + fields
    .filter(([, value]) => value != null && value !== "")
    .map(([label, value]) => '<dt>' + label + '</dt><dd>' + (label === "Command" ? '<code>' + esc(value) + '</code>' : esc(value)) + '</dd>').join("") + '</dl>';
}

function headline(item, projects) {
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
    case "proposal": {
      const { action, args } = item.proposal;
      const dest = args.destination;
      const target = dest ? [dest.project || "Outside projects", dest.chat || "New chat"].join(" / ") : "";
      const place = dest ? [dest.host, dest.path, args.chat && "#" + args.chat].filter(Boolean).join(sep()) : "";
      const mode = item.delivery ? [args.mode === "steer" ? "Steer" : args.mode === "queue" ? "Queue" : "",
        summarizes(item.proposal) ? "1 summary here" : DELIVERY[item.delivery]].filter(Boolean).join(sep()) : "";
      return '<p class="as-ct is-big" dir="auto">' + (target ? esc(target) : t) + "</p>" +
        (place ? '<p class="as-destination" dir="auto">' + esc(place) + '</p>' : '') +
        (action === "watch" ? watchPreview(args, projects) : "") +
        (mode ? '<p class="as-cd">' + esc(mode) + '</p>' : "") +
        (d ? '<div class="as-preview" dir="auto">' + d + "</div>" : "");
    }
    default: return '<p class="as-ct">' + t + "</p>" + (d ? '<p class="as-cd">' + d + "</p>" : "");
  }
}

function button(a, key) {
  const cls = "as-act" + (a.hold ? " is-hold" : a.tone === "pri" ? " is-pri" : "");
  const label = a.hold ? "Hold to " + a.label.toLowerCase() : a.label;
  return '<button type="button" class="' + cls + '" data-act="' + a.id + '" data-key="' + esc(key) + '"' + (a.hold ? ' data-hold' : "") +
    ' aria-label="' + esc(label) + '"><span>' + esc(label) + "</span></button>";
}

function sourceChat(id, label = "Open chat") {
  if (typeof id !== "string" || !CHAT_ID.test(id)) return "";
  return '<a class="as-act as-origin" aria-label="' + esc(label) + '" href="' + esc(chatUrl(id)) + '"><span>' + esc(label) + '</span>' + ICONS.open + '</a>';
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
  if (result?.state === "busy" || result?.state === "processing" || result?.processing) return '<p class="as-answer"><span class="as-spin"></span>Working on it…</p>';
  const failed = result?.state === "failed" ? '<p class="as-answer is-err">' + esc(actionLabel(result.text || "That did not work.")) + "</p>" : "";
  const hold = ["stop_run", "archive_chat", "archive_project", "set_machine_enabled", "watch", "stop_watch"].includes(p.action);
  const dismiss = p.action === "dismiss_item" ? "Decline" : "Dismiss";
  return failed + '<div class="as-acts">' + button({ id: "confirm", label: ["send_to_chat", "start_chat"].includes(p.action) ? "Approve & send" : "Confirm", tone: "pri", hold }, key) +
    button({ id: "dismiss-proposal", label: dismiss }, key) + open + "</div>";
}

export function waitingCard(item, { now, settled, priority, answered, projects = [] } = {}) {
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
    '<article class="as-card is-' + esc(item.kind) + '" tabindex="-1" data-key="' + esc(key) + '" aria-label="' + esc(itemTitle(item)) + '">' +
    source(item, now, priority) + headline(item, projects) + acts + "</article></div>";
}

const localTime = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short", timeZone: window.fuseTime.zone() });
function checkTime(label, iso) {
  if (!iso || !Number.isFinite(Date.parse(iso))) return "";
  return '<p class="as-cd">' + label + ' <time datetime="' + esc(iso) + '">' + esc(localTime.format(new Date(iso))) + '</time></p>';
}

export function delegationCard(item, needs) {
  const d = item.delegation;
  const open = sourceChat(d.chat);
  if (d.delivery === "detached") return open || '<p class="as-cd">Chat unavailable</p>';
  const key = itemKey(item);
  const watch = item.kind === "watch";
  const tone = ["failed", "interrupted", "unavailable"].includes(d.status) ? "err"
    : ["waiting", "held", "paused"].includes(d.status) ? "wait"
    : d.status === "completed" ? "ok" : item.active || d.status === "watching" ? "run" : "info";
  const status = d.status.charAt(0).toUpperCase() + d.status.slice(1);
  const label = watch || !item.active ? status : [status, DELIVERY[d.delivery]].filter(Boolean).join(sep());
  const waiting = item.active && d.chat && needs.find((i) => i.public_id === d.chat && !i.own &&
    ["question", "ask"].includes(i.kind));
  const review = waiting ? button({ id: "review", label: "Review " + (waiting.kind === "question" ? "question" : "request"), tone: "pri" }, itemKey(waiting)) : "";
  const controls = cardActions(item).map((a) => button(a, key)).join("");
  return '<article class="as-card is-' + item.kind + '" tabindex="-1" data-key="' + esc(key) + '" data-delegation="' + esc(d.id) + '">' +
    '<div class="as-src"><i class="as-dot is-' + tone + '"></i><span>' + esc(label) + '</span></div>' +
    '<p class="as-ct" dir="auto">' + esc(itemTitle(item)) + '</p>' +
    (d.detail && d.detail !== d.result ? '<p class="as-cd" dir="auto">' + esc(d.detail) + '</p>' : "") +
    (watch ? checkTime("Last check", d.last_check_at) + (item.actions.includes("pause") ? checkTime("Next check", d.next_check_at) : "") : checkTime("Requested", d.at)) +
    (d.result ? '<div class="as-md as-report" dir="auto">' + renderMarkdown(d.result) + '</div>' : "") +
    (review || controls || open ? '<div class="as-acts">' + review + controls + open + '</div>' : "") + '</article>';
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
      call.steps.map((step) => '<div class="as-step-call">' + callLine(step) + esc([step.source && String(step.source).replace(" · ", sep()), step.detail].filter(Boolean).join(sep())) + '</div>').join("") + '</div>';
  }).join("") + '</details>';
}

function parseSource(raw) {
  let ref;
  try { ref = JSON.parse(raw); } catch (_) { return null; }
  if (typeof ref.chat !== "string" || !CHAT_ID.test(ref.chat) || typeof ref.message_id !== "string" || !["user", "assistant", "tool"].includes(ref.role)) return null;
  const url = chatUrl(ref.chat) + "&message=" + encodeURIComponent(ref.message_id.toWellFormed());
  return '<a class="as-citation" href="' + esc(url) + '">Selected source ' + ICONS.open + '</a>';
}

export function handoffLine(id, label, spinning = true) {
  return '<button type="button" class="as-handoff" data-act="update" data-id="' + esc(id) + '" data-delegation="' + esc(id) + '">' +
    (spinning ? '<span class="as-spin" aria-hidden="true"></span>' : '') + '<span>' + esc(label) + '</span>' + ICONS.next + '</button>';
}

export function messageBody(msg, { pending, settled, items, debug, projects, delegation, handoff, active }) {
  if (msg.role === "user") {
    const marker = /\n\n\[Selected source: (\{[^\n]+\})\]$/.exec(msg.content);
    const ref = marker && parseSource(marker[1]);
    const text = ref ? msg.content.slice(0, marker.index) : msg.content;
    return '<div class="as-bubble" dir="auto">' + esc(text) + (ref || "") + '</div>';
  }
  if (active && !debug) return "";
  const answer = active || handoff ? "" : finalAnswer(msg);
  let html = answer ? '<div class="as-md" dir="auto">' + renderMarkdown(answer) + "</div>" : "";
  function decision(item, answered = false) {
    // Don't flash a previously declined decision while receipts are loading.
    if (!settled) return;
    items.set(itemKey(item), { item });
    html += waitingCard(item, { settled, answered, projects });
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
      html += '<figure class="as-image"><a href="' + url + '" target="_blank" rel="noopener"><img loading="lazy" width="720" height="540" src="' + url + '" alt="' + title + '"></a>' +
        '<figcaption>' + title + sourceChat(image.chat) + '</figcaption></figure>';
    }
    // A workspace batch commits one change. The live card replaces its static receipt.
    const cards = results.delegationIds.map(delegation).filter((card) => card != null);
    if (cards.length) html += cards.join("");
    else for (const text of results.receipts) html += receipt(text);
    for (const proposal of results.proposals) {
      const result = settled?.[proposal.id];
      if (handoff === "sending" && summarizes(proposal) && result?.confirm) {
        html += handoffLine(proposal.id, "Sending request…");
        continue;
      }
      const card = result?.state === "done" ? delegation(proposal.id) : null;
      if (card == null && result?.state === "done" && summarizes(proposal)) continue;
      if (card == null) decision(proposalItem(proposal));
      else html += card;
    }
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
  return '<div class="as-dr" tabindex="-1" data-key="' + esc(itemKey(item)) + '">' + (item.public_id ? '<a class="as-dr-l" href="' + esc(chatUrl(item.public_id)) + '">' + body + "</a>" : '<div class="as-dr-l">' + body + "</div>") + stop + "</div>";
}
