// Presentation only. The live thread, archive and the brief's last_seen never reset.
import { itemKey, itemTitle, KINDS, traceResults } from "./state.js";
import { esc } from "./md.js";

const AWAY = 30 * 60 * 1000;

// Work backwards through server-stamped turns, not the last visit of this browser.
// The boundary is the prior reply, so its successor's question stays visible too.
function conversationBoundary({ messages, run, updated_at }, now) {
  const live = run && ["queued", "running"].includes(run.status);
  let nextStart = now;
  for (let i = messages.length - 1; i >= 0; i--) {
    const msg = messages[i];
    if (msg.role !== "assistant") continue;
    if (live && msg.id === run.message_id) {
      nextStart = Date.parse(run.created_at || updated_at) || now;
      continue;
    }
    const last = i === messages.length - 1;
    const end = Date.parse(msg.endedAt || msg.created_at || (last ? updated_at : ""));
    // An undated older reply cannot establish continuity with the current exchange.
    if (!Number.isFinite(end)) {
      if (!last) return msg.id;
      continue;
    }
    if (nextStart - end > AWAY) return msg.id;
    nextStart = end - (msg.elapsedMs || 0);
  }
  return "";
}

export function windowStart(messages, boundary) {
  if (!boundary) return 0;
  // A boundary that has rolled out of the live window precedes all current rows.
  return messages.findIndex((m) => m.id === boundary) + 1;
}

export function workspaceWindow() {
  let boundary = "", latest = null, hiddenAt = null, expanded = false;
  return {
    // The initial snapshot cannot acknowledge unread work until we know it will be shown.
    get peek() { return latest === null || hiddenAt !== null || Boolean(boundary); },
    get boundary() { return boundary; },
    get expanded() { return expanded; },
    leave(now) { hiddenAt ??= now; },
    enter(now) {
      if (hiddenAt === null) return false;
      if (expanded && now - hiddenAt > AWAY) {
        expanded = false;
        boundary = null; // Discard the paged archive even when the whole live window is recent.
      }
      hiddenAt = null;
      latest = null;
      return !expanded;
    },
    accept(thread, now, cached = false) {
      const id = thread.run?.id || thread.messages.at(-1)?.id || "";
      // A refresh of the same turn must not blank a page somebody is reading.
      // A cached foreground preview is provisional until the new server snapshot.
      if (hiddenAt !== null || latest === id) return false;
      if (!cached) latest = id;
      if (expanded) return false;
      const next = conversationBoundary(thread, now);
      if (next === boundary) return false;
      boundary = next;
      return true;
    },
    restore() {
      expanded = true;
      boundary = "";
    },
  };
}

// Working narration precedes the final tool or delivery, just as in chat_views.final_report_text.
export function finalAnswer(msg) {
  if (!msg.segments?.length) return msg.content || "";
  let answer = "";
  for (const segment of msg.segments) {
    if (segment.type === "tool" || segment.type === "delivery") answer = "";
    else if (segment.type === "content") answer += segment.text || "";
  }
  return answer.trim();
}

export function handoffState(msg, settled, delegations) {
  for (const tool of msg.tools || []) {
    const results = traceResults(tool);
    for (const p of results.proposals) {
      if (!summarizes(p)) continue;
      const receipt = settled?.[p.id];
      if (receipt?.state === "busy" && receipt.confirm) return "sending";
      if (receipt?.state !== "done") continue;
      const d = delegations.get(p.id)?.delegation;
      if (!d && receipt.confirm) return "sending";
      if (d?.summarize) return d.summary_status || d.status;
    }
  }
  return "";
}

export function summarizes(p) {
  return ["start_chat", "send_to_chat", "follow_chat", "create_project"].includes(p.action) &&
    (p.action !== "create_project" || Boolean(p.args.text || p.args.objective)) &&
    (p.args.delivery || (p.args.mode === "steer" ? "detached" : "await")) === "await";
}

const NEEDS = new Set(["ask", "proposal", "question", "held", "failed", "schedule"]);
const LABELS = { ask: "Approval", proposal: "Review", question: "Question", held: "On hold", failed: "Failed",
  schedule: "Failed", run: "Running", agents: "Workers", command: "Running", worker: "Running" };

export function activityGroups(needs, moving, board) {
  const groups = [new Map(), new Map()];
  const originals = new Map(board.moving.filter((i) => i.kind === "run").map((i) => [i.ref, i]));
  for (const item of [...needs.filter((i) => NEEDS.has(i.kind)), ...moving]) {
    const origin = item.delegation && originals.get(item.ref);
    const project = origin?.project || item.project;
    const blocked = ["waiting", "held"].includes(item.delegation?.status);
    const group = groups[NEEDS.has(item.kind) || blocked ? 0 : 1];
    const id = project?.id ? "project:" + project.id : item.public_id || itemKey(item);
    const bucket = group.get(id) || { project: project?.name, rows: [] };
    const title = itemTitle(origin || item);
    const tone = blocked ? "wait" : KINDS[item.kind]?.tone || "run";
    const label = blocked ? "Waiting" : LABELS[item.kind];
    bucket.rows.push({ key: itemKey(item), label, tone, title });
    group.set(id, bucket);
  }
  return groups.map((group) => [...group.values()]);
}

export function railHtml(groups, overflow) {
  return groups.map((list, i) => {
    if (!list.length) return "";
    const name = i ? "Running" : "Needs you";
    const count = list.reduce((n, g) => n + g.rows.length, 0);
    return '<section><h3>' + name + '<span class="as-count">' + count + '</span></h3>' + list.map(({ project, rows }) =>
      '<div class="as-stack">' + (project ? '<b dir="auto">' + esc(project) + '</b>' : '') + rows.map((r) =>
        '<button type="button" data-act="inspect" data-key="' + esc(r.key) + '" title="' + esc(r.title) + '">' +
        '<i class="as-dot is-' + r.tone + '"></i><span dir="auto">' + esc(r.title) + '</span><small>' + r.label + '</small></button>'
      ).join("") + '</div>').join("") + '</section>';
  }).join("") + (overflow ? '<p class="as-overflow">' + overflow + ' more activity items not shown</p>' : '');
}
