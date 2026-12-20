// Presentation only. The live thread, archive and the brief's last_seen never reset.
import { itemKey, itemTitle, KINDS, traceResults } from "./state.js";
import { esc } from "./md.js";

const AWAY = 30 * 60 * 1000;

export function returning(saved, updated, now) {
  const at = saved?.at || Date.parse(updated);
  return Number.isFinite(at) && now - at > AWAY;
}

export function windowStart(messages, boundary) {
  if (!boundary) return 0;
  // A boundary that has rolled out of the live window precedes all current rows.
  return messages.findIndex((m) => m.id === boundary) + 1;
}

export function workspaceWindow(thread) {
  const key = "fuse.assistant.window." + thread.id;
  function read() {
    try { return JSON.parse(localStorage.getItem(key)) || {}; } catch (_) { return {}; }
  }
  const saved = read();
  let boundary = saved.boundary || "";
  let away = returning(saved, thread.updated_at, Date.now());
  let hiddenAt = 0;
  function save() {
    try { localStorage.setItem(key, JSON.stringify({ at: Date.now(), boundary })); } catch (_) {}
  }
  return {
    get peek() { return away || Boolean(boundary) || document.hidden; },
    get boundary() { return boundary; },
    remember() { if (!document.hidden) save(); },
    leave() {
      if (hiddenAt) return;
      hiddenAt = Date.now();
      save();
    },
    enter() {
      if (!hiddenAt) return;
      const last = Math.max(hiddenAt, read().at || 0);
      away = returning({ at: last }, null, Date.now());
      hiddenAt = 0;
      return away;
    },
    accept(t) {
      if (document.hidden) return false;
      const reset = away;
      if (away) {
        const live = ["queued", "running"].includes(t.run?.status);
        const index = live ? t.messages.findIndex((m) => m.id === t.run.message_id) : t.messages.length;
        // Keep the whole active turn, even when it began while the tab was away.
        const first = live && t.messages[index - 1]?.role === "user" ? index - 1 : index;
        boundary = t.messages[first - 1]?.id || "";
        away = false;
      }
      save();
      return reset;
    },
    restore() {
      away = false;
      boundary = "";
      save();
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
