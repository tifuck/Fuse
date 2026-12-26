// The assistant page's model without the DOM: the board as cards and groups,
// the avatar's state, the brief's fallback text, the assistant thread's
// question and proposal cards, and the reducer for socket events.
import { applyProgress } from "./live.js";
import { CHAT_ID, mdText } from "./md.js";

// How each board kind reads on a card, and the colour of its dot.
export const KINDS = {
  ask: { label: "needs your OK", tone: "wait" },
  question: { label: "asks you", tone: "info" },
  proposal: { label: "wants your OK", tone: "wait" },
  followup: { label: "follow-up", tone: "wait" },
  failed: { label: "failed", tone: "err" },
  schedule: { label: "schedule failed", tone: "err" },
  unread: { label: "finished", tone: "ok" },
  held: { label: "on hold", tone: "wait" },
  notice: { label: "notice", tone: "info" },
  run: { label: "working", tone: "run" },
  agents: { label: "subagents", tone: "run" },
  command: { label: "background", tone: "run" },
};

// The overview's panels, in order. `kinds` null takes every item of its list
// no other panel claims; `keep` panels show while empty; `stat` ones get a
// count in the at-a-glance strip, labelled `short`.
export const PANELS = [
  { id: "wait", label: "Waiting on you", short: "Waiting", tone: "wait", kinds: ["question", "proposal", "ask", "held", "followup"], keep: true, stat: true,
    empty: "Nothing waits on you. Asks and questions from your chats land here." },
  { id: "failed", label: "Failed", short: "Failed", tone: "err", kinds: ["failed", "schedule"], stat: true },
  { id: "run", label: "Running", short: "Running", tone: "run", kinds: null, work: true, keep: true, stat: true, empty: "No chats are running." },
  { id: "ready", label: "Finished", short: "Finished", tone: "ok", kinds: ["unread"], stat: true },
  { id: "notice", label: "Notices", short: "Notices", tone: "info", kinds: null },
];

export const LEVELS = [
  { id: "off", label: "Off", line: "Stays in its own thread. Sees nothing else." },
  { id: "see", label: "See", line: "Knows which chats exist, their status and recaps." },
  { id: "read", label: "Read", line: "Also reads transcripts to brief you and answer questions." },
  { id: "suggest", label: "Suggest", line: "Also drafts messages and actions. You confirm each one." },
  { id: "act", label: "Act", line: "Also sends messages and starts, stops or resumes runs for you." },
];

export const INVOLVEMENTS = [
  { id: "urgent", label: "Only urgent", line: "Blocking or destructive decisions only." },
  { id: "important", label: "Important", line: "Decisions that block work, cost money, touch security or are hard to undo." },
  { id: "everything", label: "Everything", line: "Every question your chats ask." },
];

export const FEATURES = [
  { id: "brief", label: "Brief", line: "Request a written summary in Activity." },
  { id: "push", label: "Notifications", line: "Push notifications for chats and tasks on all subscribed devices." },
  { id: "answer_asks", label: "Answer permission asks", line: "Propose allowing or denying a tool request for your review.", warn: "It can approve commands on your machines. Never secrets or denylisted commands." },
  { id: "memory", label: "Memory", line: "Use saved personal notes when enabled on your account. Conversation history is saved separately." },
];

export const PROPOSAL_ACTIONS = [
  "send_to_chat", "send_to_agent", "dismiss_item", "start_chat", "stop_run", "resume_run", "answer_ask", "create_project",
  "set_machine_enabled", "rename_chat", "rename_project", "archive_chat", "archive_project", "watch", "stop_watch", "follow_chat",
];

const DESTRUCTIVE = /\b(?:rm|rmdir|del|delete|drop|truncate|kill|pkill|killall|shutdown|reboot|poweroff|mkfs|dd|wipe|destroy|purge|uninstall|format)\b|reset\s+--hard|push\s+(?:-f|--force)|clean\s+-\w*f/i;

export function itemKey(item) {
  if (item.delegation) return ["delegation", item.delegation.id, item.ref].join(":");
  return [item.kind, item.ref ?? "", item.public_id ?? "", item.at ?? ""].join(":");
}

export function itemTitle(item) {
  return String(item.title || (item.project && item.project.name) || "Untitled").trim();
}

// The actions on a waiting card. A card with nothing else gets Open chat.
export function cardActions(item) {
  const out = [];
  const actions = Array.isArray(item.actions) ? item.actions : [];
  if (item.kind === "held") {
    // shortcut: no route lists a chat's held queue items, so Send opens the
    // chat, whose queue has Send now. Upgrade when core adds a release route.
    if (actions.includes("open")) out.push({ id: "open", label: "Open to send", tone: "pri" });
    return out;
  }
  for (const a of actions) {
    if (a === "allow" && (!item.detail || item.detail.endsWith("…"))) continue;
    if (a === "release") out.push({ id: "release", label: "Resume queue", tone: "pri" });
    else if (a === "cancel-queued") out.push({ id: a, label: "Cancel message", hold: true });
    else if (a === "check") out.push({ id: "check", label: "Check now" });
    else if (a === "pause") out.push({ id: "pause", label: "Pause" });
    else if (a === "allow") out.push({ id: "allow", label: "Allow", tone: "pri", hold: DESTRUCTIVE.test(item.detail || "") });
    else if (a === "deny") out.push({ id: "deny", label: "Deny" });
    else if (a === "resume") out.push({ id: "resume", label: "Resume", tone: "pri" });
    else if (a === "dismiss") out.push({ id: "dismiss", label: "Dismiss" });
    else if (a === "stop") out.push({ id: "stop", label: "Stop", hold: true });
  }
  if (item.ack && ["question", "failed", "schedule", "followup"].includes(item.kind) && !actions.includes("dismiss")) {
    out.push({ id: "dismiss", label: "Dismiss" });
  }
  if (!out.length && actions.includes("open")) out.push({ id: "open", label: "Open chat", tone: "pri" });
  return out;
}

// The request a card action makes, through the chat's own routes.
export function actionRequest(item, action) {
  const enc = encodeURIComponent;
  if (item.delegation && !item.actions.includes(action)) return null;
  if (item.kind === "worker" && action === "release") return { url: "/assistant/delegations/" + enc(item.delegation.id) + "/release", body: {} };
  if (item.kind === "worker" && action === "cancel-queued") return {
    url: "/chat/threads/" + enc(item.public_id) + "/queue/as-" + enc(item.delegation.id), method: "DELETE",
  };
  if (item.kind === "watch") {
    const url = "/schedules/" + enc(item.ref);
    if (action === "check") return { url: url + "/check", body: {} };
    if (action === "stop") return { url, method: "PATCH", body: { enabled: false } };
    if (action === "pause" || action === "resume") return { url, method: "PATCH", body: { paused: action === "pause" } };
    return null;
  }
  if ((action === "allow" || action === "deny") && item.public_id && item.ref) {
    return { url: "/chat/threads/" + enc(item.public_id) + "/permissions/" + enc(item.ref), body: { action } };
  }
  if (action === "resume" && item.ref) return { url: "/chat/runs/" + enc(item.ref) + "/resume", body: null };
  if (action === "stop" && item.ref) return { url: "/chat/runs/" + enc(item.ref) + "/cancel", body: null };
  if (action === "dismiss" && ["question", "failed", "schedule", "followup"].includes(item.kind) && item.ack) return { url: "/assistant/acks", body: { ack: item.ack } };
  if (action === "dismiss" && item.fromChat && item.public_id) return { url: "/assistant/questions/" + enc(item.public_id) + "/dismiss", body: null };
  if (action === "dismiss" && item.kind === "notice" && item.ref != null) return { url: "/chat/notices/" + enc(item.ref) + "/dismiss", body: null };
  return null;
}

// What a done action says, in the toast.
export const ACTION_DONE = { allow: "Allowed", deny: "Denied", resume: "Resuming", stop: "Stopping", dismiss: "Dismissed",
  release: "Requeued", "cancel-queued": "Message cancelled" };

// A chat's open question from the board (app/chat_questions.py) takes the
// same card as the assistant's own; its answers fill that chat's composer.
export function chatQuestion(item) {
  if (item.kind !== "question" || item.question) return item;
  return { ...item, fromChat: true, question: { id: item.public_id, question: item.detail, options: item.options || [], chat: item.public_id } };
}

export function visibleNeeds(needs, settled) {
  return (needs || []).filter((i) => settled?.[i.ack]?.state !== "dismissed").map(chatQuestion);
}

export function inQuiet(quiet, date) {
  if (!quiet || !quiet.from || !quiet.to) return false;
  const { from, to, timezone } = quiet;
  if (from === to) return false;
  let now;
  try {
    now = date.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", hourCycle: "h23", timeZone: timezone });
  } catch (_) {
    // The saved zone may be newer than this browser's time zone data.
    return false;
  }
  return from < to ? now >= from && now < to : now >= from || now < to;
}

// idle | thinking | working | needs | done | error | sleeping.
export function avatarState({ flash, thinking, waiting, failed, moving, quiet, now }) {
  if (flash) return flash;
  if (thinking) return "thinking";
  if (waiting > 0) return "needs";
  if (failed > 0) return "error";
  if (inQuiet(quiet, now)) return "sleeping";
  if (moving > 0) return "working";
  return "idle";
}

// What the counts mean: waiting is what blocks work until the user acts
// (asks, held messages); failed is a failure not yet dismissed; asked is
// a chat's closing question; none of the others is counted as needing the user.
// The flash a board change earns: error when a failure appeared, done when
// work in motion finished without one.
export function boardFlash(prev, next) {
  if (!prev || !next) return null;
  const keys = (list) => new Set((list || []).map(itemKey));
  const before = keys(prev.needs);
  if ((next.needs || []).some((i) => (i.kind === "failed" || i.kind === "schedule") && !before.has(itemKey(i)))) return "error";
  const now = new Set((next.moving || []).map((i) => i.kind + ":" + (i.ref ?? i.public_id)));
  if ((prev.moving || []).some((i) => i.kind === "run" && !now.has(i.kind + ":" + (i.ref ?? i.public_id)))) return "done";
  return null;
}

export function tagCounts(needs, moving) {
  return {
    waiting: needs.filter((i) => i.kind === "ask" || i.kind === "held").length,
    failed: needs.filter((i) => i.kind === "failed" || i.kind === "schedule").length,
    asked: needs.filter((i) => i.kind === "question").length,
    ready: needs.filter((i) => i.kind === "unread").length,
    running: moving.filter((i) => i.kind === "run" || i.kind === "agents").length,
  };
}

// Only a receipt can identify the run. A later run in the same chat is not it.
export function delegationItems(delegations = []) {
  const items = new Map();
  for (const d of delegations) {
    if (typeof d?.id !== "string" || !d.id || typeof d.status !== "string" || items.has(d.id)) continue;
    const watch = Boolean(d.schedule);
    const ref = watch ? d.schedule : d.run_id;
    const active = ["queued", "running", "waiting", "held"].includes(d.status);
    const actions = [];
    if (typeof ref === "string" && /^[\w-]+$/.test(ref) && d.delivery !== "detached") {
      if (watch && d.enabled !== false && !["cancelled", "expired", "unavailable"].includes(d.status)) {
        actions.push("check", d.paused || d.status === "paused" ? "resume" : "pause", "stop");
      } else if (!watch && d.status === "interrupted") actions.push("resume");
      else if (!watch && active && d.status !== "held") actions.push("stop");
    }
    if (!watch && d.chat && !ref && d.delivery !== "detached" && ["held", "queued"].includes(d.status)) {
      if (d.status === "held") actions.push("release");
      actions.push("cancel-queued");
    }
    items.set(d.id, { kind: watch ? "watch" : "worker", delegation: d, title: d.title, public_id: d.chat, ref, active, actions });
  }
  return items;
}

export function boardPanels(needs, moving, delegations = new Map()) {
  const claimed = new Set(PANELS.flatMap((p) => p.kinds || []));
  const panels = PANELS.map((p) => ({
    ...p,
    items: (p.work ? moving : needs).filter((i) => (p.kinds ? p.kinds.includes(i.kind) : !claimed.has(i.kind))),
  }));
  const work = [...delegations.values()].filter((i) => i.delegation.delivery !== "detached");
  if (work.length) {
    const active = work.filter((i) => i.kind === "worker" && i.active);
    const runs = new Set(active.map((i) => i.ref).filter(Boolean));
    const running = panels.find((p) => p.work);
    running.items = [...active, ...running.items.filter((i) => i.kind !== "run" || !runs.has(i.ref))];
    panels.splice(panels.indexOf(running) + 1, 0,
      { id: "watching", label: "Watching", tone: "run", items: work.filter((i) => i.kind === "watch") },
      { id: "recent", label: "Recent work", tone: "info", items: work.filter((i) => i.kind === "worker" && !i.active) });
  }
  return panels;
}

export function greeting(date) {
  const h = date.getHours();
  if (h < 5) return "Still up?";
  if (h < 12) return "Good morning";
  if (h < 18) return "Good afternoon";
  return "Good evening";
}

export function relTime(iso, now) {
  const t = Date.parse(iso);
  if (!Number.isFinite(t)) return "";
  const s = Math.max(0, (now.getTime() - t) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return Math.floor(s / 60) + " min ago";
  if (s < 86400) return Math.floor(s / 3600) + " h ago";
  if (s < 172800) return "yesterday";
  return Math.floor(s / 86400) + " days ago";
}

const plural = (n, one, many) => n + " " + (n === 1 ? one : many);

function chatLink(item) {
  const title = mdText(itemTitle(item)) || "A chat";
  return item.public_id && CHAT_ID.test(item.public_id) ? "[" + title + "](fuse:chat/" + item.public_id + ")" : title;
}

function names(items, max = 2) {
  const shown = items.slice(0, max).map(chatLink);
  const rest = items.length - shown.length;
  if (rest > 0) return shown.join(", ") + " and " + plural(rest, "other", "others");
  return shown.length > 1 ? shown.slice(0, -1).join(", ") + " and " + shown[shown.length - 1] : shown[0];
}

// The brief written from the board alone, while no brief text exists
// (the brief feature is off, or none was written yet). Markdown.
export function briefFallback(needs, moving) {
  const of = (list, ...kinds) => list.filter((i) => kinds.includes(i.kind));
  const out = [];
  const asks = of(needs, "ask");
  if (asks.length) out.push(asks.length === 1 ? chatLink(asks[0]) + " is waiting for your OK." : plural(asks.length, "chat is", "chats are") + " waiting for your OK.");
  const qs = of(needs, "question");
  const asked = qs.filter((i) => i.fromChat);
  if (asked.length === 1) out.push(chatLink(asked[0]) + " asks: " + mdText(asked[0].question.question));
  else if (asked.length) out.push(names(asked) + " have questions for you.");
  if (qs.length > asked.length) out.push("I have a question for you.");
  const ps = of(needs, "proposal");
  if (ps.length) out.push(ps.length === 1 ? "One thing of mine waits for your confirmation." : ps.length + " things of mine wait for your confirmation.");
  const failed = of(needs, "failed", "schedule");
  if (failed.length) out.push(names(failed) + (failed.length === 1 ? " failed." : " failed."));
  const followups = of(needs, "followup");
  if (followups.length) out.push("Follow up on " + names(followups) + ".");
  const held = of(needs, "held");
  if (held.length) out.push(names(held) + (held.length === 1 ? " has" : " have") + " messages on hold.");
  const done = of(needs, "unread");
  if (done.length) out.push(names(done, 3) + " finished.");
  const runs = of(moving, "run", "agents");
  if (runs.length) out.push(runs.length <= 2 ? names(runs) + (runs.length === 1 ? " is" : " are") + " still working." : plural(runs.length, "chat is", "chats are") + " working.");
  const notes = of(needs, "notice");
  if (notes.length && out.length < 4) out.push(notes.length === 1 ? mdText(itemTitle(notes[0])) + "." : plural(notes.length, "notice", "notices") + " for you.");
  if (!out.length) return "All quiet. Nothing needs you right now.";
  return out.join(" ");
}

export function clip(text, n) {
  const s = String(text || "");
  return s.length > n ? s.slice(0, n - 1).trimEnd() + "\u2026" : s;
}

function parseJson(value) {
  if (value && typeof value === "object") return value;
  if (typeof value !== "string" || !value.trim().startsWith("{")) return null;
  try {
    const out = JSON.parse(value);
    return out && typeof out === "object" ? out : null;
  } catch (_) {
    return null;
  }
}

// A legacy ask_user call as a question card: {id, question, options, chat}, or
// null. Its arguments come from the trace's args (or the fields themselves),
// else from a JSON tool result that repeats them.
export function askOf(trace) {
  if (!trace || trace.name !== "ask_user" || (trace.status && trace.status !== "done")) return null;
  let src = parseJson(trace.args) || parseJson(trace.arguments) || (trace.question ? trace : null);
  if (!src) {
    const out = parseJson(trace.output);
    src = out && (out.question ? out : parseJson(out.asked));
  }
  if (!src || typeof src.question !== "string" || !src.question.trim()) return null;
  const options = Array.isArray(src.options)
    ? src.options.filter((o) => typeof o === "string" && o.trim()).map((o) => o.trim().slice(0, 60)).slice(0, 4)
    : [];
  const chat = typeof src.chat === "string" && CHAT_ID.test(src.chat) ? src.chat : null;
  const source = parseJson(trace.output)?.source_ack;
  const sourceAck = chat && typeof source === "string" && source.startsWith("question:") ? source : null;
  return { id: String(trace.id || ""), question: src.question.trim().slice(0, 200), options, chat, ...(sourceAck ? { sourceAck } : {}) };
}

// A tool result that is a proposal: {id, action, summary, args, sig}, or null.
function validProposal(p) {
  if (!p || typeof p !== "object") return null;
  if (typeof p.id !== "string" || !p.id || typeof p.sig !== "string" || !p.sig) return null;
  if (!PROPOSAL_ACTIONS.includes(p.action) || !(typeof p.summary === "string" || typeof p.label === "string")) return null;
  return p.args && typeof p.args === "object" && !Array.isArray(p.args) ? p : null;
}

export function proposalOf(trace) {
  return validProposal(parseJson(trace?.output)?.proposal);
}

// Only structured tool output can create cards or embed media.
export function traceResults(trace) {
  const out = parseJson(trace?.output);
  const bundle = trace?.name === "run_code" ? out : null;
  const list = (value) => Array.isArray(value) ? value : [];
  return {
    proposals: [out?.proposal, ...list(bundle?.proposals)].map(validProposal).filter(Boolean),
    images: list(bundle?.images).filter((i) => typeof i?.url === "string" &&
      /^\/(?:assistant\/media\/(?:[\w-]+\/)*[\w-]+(?:\.[\w-]+)?|chat\/runs\/[\w-]+\/images\/[\w-]+)(?:\?[\w%&=.+-]+)?$/.test(i.url)),
    receipts: list(bundle?.receipts).filter((r) => typeof r === "string" && r.trim()),
    delegationIds: list(bundle?.delegation_ids).filter((id) => typeof id === "string" && id),
  };
}

// Debug is a projection, not a trace dump. Errors may contain whole tool
// responses, and web result URLs may carry credentials or signed queries.
const ISSUES = new Map(Object.entries({
  invalid_arguments: "Invalid arguments", refused: "Request refused", disabled: "Tool disabled",
  unavailable: "Tool unavailable", unknown_outcome: "Outcome unknown", timeout: "Timed out", code_error: "Code failed",
}));

function debugText(value) {
  if (typeof value !== "string") return "";
  if (/(?:authorization|bearer|password|secret|token|api[_-]?key|signature|reasoning|\b(?:sig|ack)\b)|https?:\/\/[^\s]+[?@]/i.test(value)) return "[hidden]";
  return value;
}

export function callDetails(trace) {
  const debug = trace.name === "run_code" ? parseJson(trace.output)?.debug : null;
  const steps = Array.isArray(debug) ? debug.filter((d) => typeof d?.operation === "string").map((d) => ({
    name: debugText(d.operation), status: debugText(d.status), ms: Number.isFinite(d.ms) ? d.ms : null,
    source: debugText(d.source), detail: debugText(d.detail),
  })) : [];
  const sources = new Set();
  if (trace.name === "read_chat" && trace.title) sources.add(debugText(trace.title));
  if (trace.name === "web_search" || trace.name === "fetch_url") {
    for (const row of [trace, ...(Array.isArray(trace.results) ? trace.results : [])]) {
      if (!/^https?:\/\//i.test(row?.url)) continue;
      try { sources.add(new URL(row.url).hostname); } catch (_) {}
    }
  }
  return {
    name: debugText(trace.name), status: debugText(trace.status),
    ms: [trace.call_duration_ms, trace.duration_ms, trace.execution_duration_ms, trace.elapsed_ms, trace.latency_ms, trace.ms].find(Number.isFinite),
    code: trace.name === "run_code" ? debugText(trace.code) : "",
    issue: trace.status === "error" || trace.error ? ISSUES.get(trace.kind) || "Call failed" : "",
    sources: [...sources], steps,
  };
}

// Only generated labels and receipts carry these legacy target suffixes.
// Never run this over the message, command or the conversation itself.
export function actionLabel(text) {
  if (/^(Allowed once|Denied):/.test(text)) return text;
  return text.replace(/\s+\[[\w-]+\](?=$|[.,;:]| (?:on|at|to|and|in)\b)/g, "");
}

export function proposalItem(p) {
  const { text = p.args.objective, request, chat } = p.args;
  const detail = p.action === "answer_ask" ? request : p.action === "dismiss_item" ? p.args.detail : text;
  let title = typeof p.label === "string" && p.label.trim();
  if (!title) {
    title = p.summary || "Confirm action";
    if (p.action === "create_project") title = title.split(" and start a chat with this objective:\n")[0];
    else if (p.action === "answer_ask" && request) title = title.replace(/: .* in “/, " in “");
    else if (text) title = title.replace(/: [“"].*$/s, "");
    title = actionLabel(title);
  }
  const handoff = ["start_chat", "send_to_chat", "follow_chat"].includes(p.action) || (p.action === "create_project" && text);
  const delivery = handoff ? p.args.delivery || (p.args.mode === "steer" ? "detached" : "await") : null;
  if (p.action === "watch") title = "Watch “" + p.args.name + "”";
  if (p.action === "stop_watch") title = "Stop watching “" + p.args.name + "”";
  return { kind: "proposal", ref: p.id, public_id: chat, title, detail: typeof detail === "string" ? detail : "", at: "", actions: [], proposal: p, delivery };
}

// A user row that is the person speaking, not Fuse's own wake or nudge.
export function isUserTurn(msg) {
  return msg && msg.role === "user" && !String(msg.content || "").trimStart().startsWith("[Fuse");
}

// The last ask_user call the user has not answered yet (no user turn after
// it), with the message that holds it.
export function pendingQuestion(messages, settled) {
  for (let i = (messages || []).length - 1; i >= 0; i -= 1) {
    const m = messages[i];
    if (isUserTurn(m)) return null;
    if (m.role !== "assistant") continue;
    const tools = m.tools || [];
    for (let j = tools.length - 1; j >= 0; j -= 1) {
      const ask = askOf(tools[j]);
      if (ask) return settled?.[ask.sourceAck || "assistant-question:" + m.id]?.state === "dismissed" ? null : { ...ask, messageId: m.id };
    }
  }
  return null;
}

// Proposals since the user last spoke that are not settled here yet.
export function openProposals(messages, settled) {
  const out = [];
  for (let i = (messages || []).length - 1; i >= 0; i -= 1) {
    const m = messages[i];
    if (isUserTurn(m)) break;
    if (m.role !== "assistant") continue;
    const proposals = (m.tools || []).flatMap((t) => traceResults(t).proposals);
    out.unshift(...proposals.filter((p) => !["done", "dismissed"].includes(settled?.[p.id]?.state)));
  }
  return out;
}

export function questionItem(q, messageId) {
  return { kind: "question", ref: messageId, ack: q.sourceAck || "assistant-question:" + messageId, public_id: q.chat, title: q.question, question: q, own: true };
}

export function errorItem(msg) {
  return { kind: "failed", ref: msg.id, ack: "assistant-error:" + msg.id, title: "Assistant reply", detail: msg.error, own: true };
}

// The thread's own unresolved decisions, ahead of the board's items.
export function threadNeeds(messages, settled) {
  const out = [];
  const q = pendingQuestion(messages, settled);
  if (q) out.push(questionItem(q, q.messageId));
  for (const msg of messages || []) {
    if (msg.role !== "assistant" || !msg.error || !msg.id || msg.auto) continue;
    const item = errorItem(msg);
    if (settled?.[item.ack]?.state !== "dismissed") out.push(item);
  }
  for (const p of openProposals(messages, settled)) {
    out.push(proposalItem(p));
  }
  return out;
}

// The model the socket events change. thread is the assistant thread's
// snapshot ({id, revision, messages, run}).
export function initialModel(config) {
  return {
    threadId: config.thread && config.thread.id,
    profile: config.profile,
    board: config.board || { needs: [], moving: [] },
    thread: null,
  };
}

const TERMINAL = ["run.completed", "run.cancelled", "run.failed", "run.interrupted"];

// One socket event: {model, effects}. Effects ask main.js to act:
// "thread" (read the thread again), "flash:<state>", "brief". Other chats
// reach the board through assistant.board alone.
export function reduce(model, event) {
  const effects = [];
  const p = event.payload || {};
  const type = event.type;
  let next = model;
  if (type === "assistant.updated" && p.profile) next = { ...model, profile: p.profile };
  else if (type === "assistant.board" && p.board) {
    const flash = boardFlash(model.board, p.board);
    if (flash) effects.push("flash:" + flash);
    next = { ...model, board: p.board };
  } else if (type === "assistant.brief") effects.push("brief");
  else if (event.thread_id && event.thread_id === model.threadId) {
    const thread = model.thread;
    if (type === "run.started") {
      const sameRun = Boolean(p.run_id && thread?.run?.id === p.run_id);
      next = { ...model, thread: thread && { ...thread, run: { id: p.run_id, message_id: p.message_id, status: "running" } } };
      if (!sameRun) effects.push("thread");
    } else if (type === "run.progress") {
      const msg = thread && (thread.messages || []).find((m) => m.id === p.message_id);
      if (!msg || !applyProgress(msg, p)) effects.push("thread");
      else {
        if (thread.run && thread.run.status === "queued") thread.run.status = "running";
        next = { ...model, thread: { ...thread } };
      }
    } else if (TERMINAL.includes(type)) {
      const msg = thread && (thread.messages || []).find((m) => m.id === p.message_id);
      if (msg && p.message) Object.assign(msg, p.message);
      next = { ...model, thread: thread && { ...thread, run: null } };
      if (type === "run.completed") effects.push("flash:done");
      else if (type !== "run.cancelled") effects.push("flash:error");
      effects.push("thread");
    } else if (type === "thread.updated" && thread && p.revision > thread.revision && !thread.run) effects.push("thread");
  }
  return { model: next, effects };
}
