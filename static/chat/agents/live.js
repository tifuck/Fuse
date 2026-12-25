// Agents list, badges, live dock, open/reset.
import { S } from '../state.js';
import { sep } from '../core.js';
import { resetAgentView } from './view.js';

function agentLive(status) {
  return status === "queued" || status === "running";
}

// What a chat at rest waits for: "2 background agents and 1 background command", "" for nothing.
// A subagent's own commands are its wait, not the chat's.
function waitingText(agents, jobs) {
  const running = (jobs || []).filter((job) => !job.agent_run_id && ["running", "queued", "cancelling"].includes(String(job.state || job.status || "")));
  const monitors = running.filter((job) => job.kind === "monitor").length;
  const parts = [
    [(agents || []).filter((row) => agentLive(row.status)).length, "background agent"],
    [running.length - monitors, "background command"],
    [monitors, "monitor"],
  ].filter(([n]) => n).map(([n, label]) => `${n} ${label}${n === 1 ? "" : "s"}`);
  return parts.length > 1 ? `${parts.slice(0, -1).join(", ")} and ${parts.at(-1)}` : parts[0] || "";
}

function agentQuietSeconds(row) {
  if (row && Number.isFinite(Number(row.quiet_s))) return Math.max(0, Number(row.quiet_s));
  return agentElapsedSeconds(row && row.updated_at);
}

function agentIsStalled(row) {
  if (!row || !agentLive(row.status) || row.cancel_requested) return false;
  if (row.current === "stalled") return true;
  return agentQuietSeconds(row) >= 180;
}

function agentIsWaiting(row) {
  if (!row || !agentLive(row.status) || row.cancel_requested || agentIsStalled(row)) return false;
  if (row.current === "waiting") return true;
  return agentQuietSeconds(row) >= 60;
}

function agentElapsedSeconds(iso) {
  const t = Date.parse(iso || "");
  return Number.isFinite(t) ? Math.max(0, (Date.now() - t) / 1000) : 0;
}

// Total active time across every leg the subagent ran (spawn, task_id
// continuations, follow-ups, resumes). created_at/updated_at are wall
// clock and would count every idle gap between legs, so they are not used.
function agentDurationSeconds(row) {
  const base = Number(row && row.work_ms);
  if (!row || row.work_ms == null || !Number.isFinite(base) || base < 0) return null;
  if (!row._workAt) row._workAt = Date.now();
  const tail = row.work_live && row.status === "running" ? Date.now() - row._workAt : 0;
  return (base + Math.max(0, tail)) / 1000;
}

const AGENT_ACTIVITY_LABELS = {
  run_terminal_command: "shell",
  get_command_output: "job",
  kill_command: "kill",
  monitor: "watch",
  kill_subagent: "kill",
  web_search: "search",
  fetch_url: "fetch",
  read_file: "file",
  list_dir: "dir",
  write_file: "write",
  copy_file: "copy",
  search_replace: "edit",
  grep: "grep",
  glob: "glob",
  spawn_subagent: "agent",
  get_subagent_output: "wait",
  list_subagents: "agents",
  search_models: "models",
  load_skill: "skill",
  todo_write: "todo",
  remember: "memory",
  recall: "memory",
  forget: "memory",
  create_artifact: "artifact",
  update_artifact: "artifact",
  edit_artifact: "artifact",
  read_artifact: "artifact",
  search_tools: "tools",
  read_transcript: "transcript",
  run_code: "snippet",
  read_result: "result",
};

// "2 files", "3 searches", "1 memory": a label already plural ("tools") stays.
function countLabel(n, label) {
  if (Number(n) === 1 || label.endsWith("s")) return `${n} ${label}`;
  if (/(ch|sh|x)$/.test(label)) return `${n} ${label}es`;
  if (/[^aeiou]y$/.test(label)) return `${n} ${label.slice(0, -1)}ies`;
  return `${n} ${label}s`;
}

// "Ran 3 shells, 1 fetch": every call the subagent made so far, calls made
// inside run_code included and the run_code itself not counted.
function agentActivitySummary(row) {
  const counts = new Map();
  Object.entries(row.tool_counts && typeof row.tool_counts === "object" ? row.tool_counts : {}).forEach(([name, n]) => {
    if (name === "run_code" || !(Number(n) > 0)) return;
    const label = AGENT_ACTIVITY_LABELS[name] || name;
    counts.set(label, (counts.get(label) || 0) + Number(n));
  });
  const text = [...counts].map(([label, n]) => countLabel(n, label)).join(", ");
  return text ? `Ran ${text}` : "";
}

// The row's model, short: its provider slug and the picker's name for it.
function agentModelParts(row) {
  const id = String((row && row.model) || "");
  if (!id) return null;
  const listed = S.modelsById && S.modelsById.get(id);
  const slash = id.indexOf("/");
  return listed
    ? { provider: listed.type || "", name: listed.name || id }
    : { provider: slash > 0 ? id.slice(0, slash) : "", name: id.slice(id.lastIndexOf("/") + 1) || id };
}

function agentResumeAvailable(run) {
  if (!run || agentLive(run.status)) return false;
  // Mirror chat_store.resume_run: only interrupted/cancelled. Showing Resume
  // for a failed (e.g. provider error) run would just 409; continuing those
  // happens via spawn_subagent task_id in the main chat instead.
  if (run.status !== "interrupted" && run.status !== "cancelled") return false;
  if (run.resume_count != null && Number(run.resume_count) >= 3) return false;
  if (run.resumable != null) return Boolean(run.resumable);
  return Boolean(run.has_transcript);
}

function compactionMarkerText(line) {
  const text = String(line || "").trim().toLowerCase();
  if (text.startsWith("context compacted")) return "Context compacted. The chat history was replaced with a handoff. Nothing else was kept.";
  if (text.startsWith("context pruning")) return "Context pruned. Older tool outputs were shortened; recent results are unchanged.";
  return "";
}

export function createLive(ctx) {
  const { artifacts, composer, context, images, jobs, net, overlays, perms, picker, sidebar, traces, transcript, turns, ui, view } = ctx;
    // A subagent that reported while its background commands still run is
  // not idle: it stays running in the tree until the last one ends.
  const agentBusy = (row) => agentLive(row.status) || Boolean(jobs?.jobsFor(row.id).length);

    function agentStatusText(row) {
    // cancel_requested stays set on the finished row: only a live one is stopping.
    if (row.cancel_requested && agentLive(row.status)) {
      const stamp = Date.parse(row.cancel_requested_at || "");
      const secs = Number.isFinite(stamp) ? Math.max(0, (Date.now() - stamp) / 1000) : 0;
      if (secs >= 30) return `wedged${sep(", ")}force stop`;
      return secs >= 15 ? `stopping ${ui.formatActivityClock(secs)}` : "stopping";
    }
    if (!agentLive(row.status) && agentBusy(row)) return "running";
    if (row.status === "queued") return "queued";
    if (row.status === "completed") return "completed";
    if (row.status === "failed") return "failed";
    if (row.status === "cancelled" || row.status === "interrupted") return "stopped";
    if (agentIsStalled(row)) return "stalled";
    if (agentIsWaiting(row)) return "waiting on model";
    if (row.status === "running") return "running";
    return row.status || "unknown";
  }

    // The subagent dock clock: earlier legs plus the live message's clock.
  function agentRunWorkSeconds(run, msg) {
    const before = Math.max(0, Number(run && run.work_ms_before) || 0);
    return before / 1000 + (transcript.liveElapsedSeconds(msg, true) || 0);
  }

    // The viewed subagent's own snapshot is fresher than its list row.
  function agentRowsMerged() {
    const run = S.agentRun;
    const rows = S.agentsRows.slice();
    // An open child outside the listed window still gets its row.
    if (S.agentsOpen && run && String(run.id) === S.agentViewId && !rows.some((row) => String(row.id) === S.agentViewId)) {
      rows.push({ id: run.id, description: run.description || "Subagent", status: run.status, parent_run_id: run.parent_run_id, created_at: run.created_at, work_ms: null });
    }
    return rows.map((row) => run && String(run.id) === String(row.id)
      ? {
        ...row,
        status: run.status || row.status,
        cancel_requested: run.cancel_requested ?? row.cancel_requested,
        cancel_requested_at: run.cancel_requested_at || row.cancel_requested_at,
        resume_count: run.resume_count ?? row.resume_count,
        resumable: run.resumable ?? row.resumable,
        has_transcript: run.has_transcript ?? row.has_transcript,
      }
      : row);
  }

    // Spawn order, each child under its parent with tree connectors, live rows
  // first so a running child never sits at the bottom of a long list. A live
  // row under a finished parent, or one whose parent is not listed (pruned
  // from the recent window), hangs off the main agent.
  function agentTree() {
    const rows = agentRowsMerged().sort((a, b) =>
      agentBusy(b) - agentBusy(a)
      || (Date.parse(a.created_at || "") || 0) - (Date.parse(b.created_at || "") || 0) || String(a.id).localeCompare(String(b.id)));
    const byId = new Map(rows.map((row) => [String(row.id), row]));
    const kids = new Map();
    rows.forEach((row) => {
      const up = byId.get(String(row.parent_run_id ?? ""));
      const parent = up && up !== row && (agentLive(up.status) || !agentLive(row.status)) ? String(up.id) : "";
      if (!kids.has(parent)) kids.set(parent, []);
      kids.get(parent).push(row);
    });
    const out = [];
    const seen = new Set();
    const walk = (parent, prefix) => {
      const list = kids.get(parent) || [];
      list.forEach((row, index) => {
        const id = String(row.id);
        if (seen.has(id)) return;
        seen.add(id);
        const last = index === list.length - 1;
        // Tree data, not glyphs: for each ancestor level whether that ancestor
        // was the last of its siblings, and whether this row is. The theme draws it.
        out.push({ row, ancestors: prefix, last });
        walk(id, [...prefix, last]);
      });
    };
    walk("", []);
    return out;
  }

    function mainBusy() {
    return Boolean(S.streaming || traces.runIsActive(S.activeRun));
  }

    // The tree starts folded (main, the live subagents and the one on screen);
  // a click on its toggle holds the user's choice until the thread changes.
  function agentsExpanded() {
    return S.agentsFold ?? false;
  }

    function syncWorkStrip() {
    if (!S.workStripEl) return;
    const hidden = (!S.agentsListEl || S.agentsListEl.hidden) && (!S.jobsListEl || S.jobsListEl.hidden);
    if (S.workStripEl.hidden !== hidden) S.workStripEl.hidden = hidden;
  }

    function renderAgentsList() {
    if (!S.agentsListEl) return;
    if (S.toolGestureOwner === S.agentsListEl) { S.pendingAgentListPaint = true; return; }
    const viewing = S.agentsOpen ? S.agentViewId : "";
    if (!S.agentsRows.length && !viewing) {
      if (!S.agentsListEl.hidden) {
        S.agentsListEl.hidden = true;
        S.agentsListEl.replaceChildren();
      }
      syncWorkStrip();
      return;
    }
    const tree = agentTree();
    const liveCount = tree.filter((item) => agentBusy(item.row)).length;
    const expanded = agentsExpanded();
    let html = ui.agentMainRowHtml({
      state: mainBusy() ? "working" : "idle",
      live: liveCount,
      selected: !viewing,
      total: tree.length,
      expanded,
    });
    // Folded, live subagents and the viewed one still show under main.
    const shown = expanded ? tree : tree.filter((item) => agentBusy(item.row) || String(item.row.id) === viewing);
    shown.forEach((item, index) => {
      // Folded, the rows shown are one flat level under main.
      const tree = expanded ? { ancestors: item.ancestors, last: item.last } : { ancestors: [], last: index === shown.length - 1 };
      html += ui.agentRowHtml(item.row, { tree, selected: String(item.row.id) === viewing });
    });
    const shownRows = new Set([...S.agentsListEl.querySelectorAll("[data-agent-row]")].map((el) => el.dataset.agentRow));
    const counts = new Map([...S.agentsListEl.querySelectorAll("[data-count-key]")].map((el) => [el.dataset.countKey, el.textContent]));
    FuseChatDOM.reconcile(S.agentsListEl, html);
    // A tool count that went up (or a new kind of call) bumps into place.
    S.agentsListEl.querySelectorAll("[data-count-key]").forEach((el) => {
      const was = counts.get(el.dataset.countKey);
      if (was === el.textContent || !shownRows.has(el.closest("[data-agent-row]")?.dataset.agentRow)) return;
      el.classList.remove("is-bump");
      void el.offsetWidth;
      el.classList.add("is-bump");
    });
    S.agentsListEl.hidden = false;
    S.agentsListEl.classList.toggle("is-folded", !expanded);
    syncWorkStrip();
    if (S.agentsListEl._shown !== viewing) {
      S.agentsListEl._shown = viewing;
      const current = S.agentsListEl.querySelector('[aria-current="true"]');
      if (current && S.agentsListEl.scrollHeight > S.agentsListEl.clientHeight) {
        // The main row stays pinned over the top of the list.
        const main = S.agentsListEl.querySelector('[data-agent-row="main"]');
        const pinned = main && main !== current ? main.offsetHeight : 0;
        const top = current.offsetTop - S.agentsListEl.offsetTop;
        if (top < S.agentsListEl.scrollTop + pinned || top + current.offsetHeight > S.agentsListEl.scrollTop + S.agentsListEl.clientHeight) {
          S.agentsListEl.scrollTop = Math.max(0, top - pinned - current.offsetHeight);
        }
      }
    }
  }

    // "Stopping subagent…" (chat.js) leaves once that subagent is seen
  // finished, in its open transcript or in the list.
    function syncAgentStopHint() {
    for (const held of picker.heldHints()) {
      if (!held.startsWith("agent-stop:")) continue;
      const id = held.slice("agent-stop:".length);
      const run = S.agentRun && String(S.agentRun.id) === id ? S.agentRun : S.agentsRows.find((row) => String(row.id) === id);
      if (!run) picker.releaseHint(held);
      else if (!agentLive(run.status)) picker.releaseHint(held, "Stopped subagent.");
    }
  }

    function renderAgentHead() {
    syncAgentStopHint();
  }

    function syncAgentLiveDock() {
    syncAgentStopHint();
    transcript.scheduleTodoSync();
    if (!S.agentLiveDock) return;
    const stalled = Boolean(S.agentRun && agentIsStalled(S.agentRun));
    const live = Boolean(S.agentViewId && S.agentsOpen && S.agentRun && agentLive(S.agentRun.status) && S.agentViewFailCount < 3 && !stalled);
    if (!live && !stalled) {
      if (!S.agentLiveDock.hidden) S.agentLiveDock.hidden = true;
      S.agentLiveDock.setAttribute("aria-hidden", "true");
      if (S.agentLiveSpin && (S.agentLiveSpin.firstChild || S.agentLiveSpin.dataset.spinSet)) {
        S.agentLiveSpin.replaceChildren();
        delete S.agentLiveSpin.dataset.spinSet;
      }
      return;
    }
    S.agentLiveDock.hidden = false;
    S.agentLiveDock.setAttribute("aria-hidden", "false");
    if (S.agentLiveSpin) S.agentLiveSpin.hidden = !live;
    const shimmer = S.agentLiveDock.querySelector("[data-dock-status]");
    if (shimmer) shimmer.hidden = !live && !stalled;
    if (stalled) {
      ui.setLivePhase(S.agentLiveDock, "stalled");
      ui.setLiveLabelText(S.agentLiveLabel, `stalled${sep(", ")}no progress`);
      if (S.agentLiveSpin && (S.agentLiveSpin.firstChild || S.agentLiveSpin.dataset.spinSet)) {
        S.agentLiveSpin.replaceChildren();
        delete S.agentLiveSpin.dataset.spinSet;
      }
    } else if (live) {
      const msg = S.agentMsgState || {};
      if (!msg._spinOrigin) msg._spinOrigin = Date.now();
      const groups = ui.groupTraces(Array.isArray(msg.tools) ? msg.tools : []);
      const status = ui.currentActivity(msg, groups, true);
      ui.setLivePhase(S.agentLiveDock, status.phase);
      // The subagent dock mirrors the main dock of the selected view.
      {
        const line = ui.formatConsoleLiveStatus(msg, groups, {
          meter: S.agentRun.compaction && S.agentRun.compaction.meter,
          seconds: agentRunWorkSeconds(S.agentRun, msg),
        });
        ui.setLiveLabelText(S.agentLiveLabel, line.verb, line.meta, line.arg);
        if (S.agentLiveSpin) ui.setConsoleSpin(S.agentLiveSpin);
      }
    } else if (S.agentLiveSpin && (S.agentLiveSpin.firstChild || S.agentLiveSpin.dataset.spinSet)) {
      S.agentLiveSpin.replaceChildren();
      delete S.agentLiveSpin.dataset.spinSet;
    }
  }

    // A subagent the user watched work sends them back to the main agent once
  // it has reported (completed or failed) and its background commands ended.
  // Any sight of it busy arms this; only a fresh jobs read (`settled`) may
  // decide it is done.
  function leaveFinishedAgent(settled) {
    const run = S.agentRun;
    if (!S.agentsOpen || !run || String(run.id) !== S.agentViewId) return;
    if (agentBusy(run)) S.agentWatchedBusy = S.agentViewId;
    else if (settled && S.agentWatchedBusy === S.agentViewId && (run.status === "completed" || run.status === "failed")) setAgentsOpen(false);
  }

    function syncAgentsUi() {
    transcript.scheduleTodoSync();
    sidebar.syncCurrentThreadBusy();
    const view = Boolean(S.agentsOpen && S.agentViewId);
    S.root.classList.toggle("is-agent-view", view);
    if (S.agentViewEl) S.agentViewEl.hidden = !view;
    jobs.renderJobsList();
    renderAgentsList();
    renderAgentHead();
    transcript.syncWaiting();
    syncStripTimer();
    // The header's Images and Artifacts follow the transcript on screen and the subagents' rows.
    images.sync();
    artifacts.syncToggle();
  }

    // One clock for the strip: live rows tick, and an open subagent polls
  // until it is seen finished (or has failed three reads in a row).
  function syncStripTimer() {
    const polling = S.agentsOpen && S.agentViewFailCount < 3 && (!S.agentRun || agentLive(S.agentRun.status) || S.agentViewFailCount > 0);
    const need = polling || S.agentsRows.some((row) => agentLive(row.status)) || S.jobsRows.length > 0;
    if (need && !S.agentsTimer) S.agentsTimer = setInterval(agentsTick, 1000);
    else if (!need && S.agentsTimer) {
      clearInterval(S.agentsTimer);
      S.agentsTimer = 0;
    }
  }

    function agentsTick() {
    renderAgentsList();
    jobs.tickJobTimes();
    S.agentsPollTick += 1;
    if (!S.agentsOpen) {
      // Live rows in the tree refresh every few seconds on their own; the
      // socket's agent events usually beat this.
      if (S.agentsPollTick >= 4) {
        S.agentsPollTick = 0;
        if (!document.hidden && S.agentsRows.some((row) => agentLive(row.status))) view.refreshAgents({ poll: true });
      }
      syncStripTimer();
      return;
    }
    syncAgentLiveDock();
    syncStripTimer();
    if (S.agentsPollTick < 2) return;
    S.agentsPollTick = 0;
    // A hidden tab reads nothing; chat.js catches up when it shows again.
    if (document.hidden) return;
    const wsHealthy = net.isLive() && Date.now() - S.agentLastEventAt < 3000;
    // A view that failed three times in a row waits to be opened again.
    if (S.agentViewId && S.agentViewFailCount < 3 && (!S.agentRun || agentLive(S.agentRun.status) || S.agentViewFailCount) && (!wsHealthy || S.agentRun?.restarted)) view.pollAgentView({ poll: true });
    // A live socket reports every start and end; the rows only need reading
    // while one of them is still moving.
    if (!net.isLive() || S.agentsRows.some((row) => agentLive(row.status))) view.refreshAgents({ poll: true });
  }

    function setAgentsFold(open) {
    S.agentsFold = Boolean(open);
    renderAgentsList();
  }

    // Open: the selected subagent's transcript takes the main one's place (the
  // caller sets agentViewId first). Closed: back to the main agent. Without a
  // subagent to show, opening just unfolds the tree.
  function setAgentsOpen(open, { refresh = true, syncView = true } = {}) {
    if (open && !S.agentViewId) {
      setAgentsFold(true);
      if (!S.agentsRows.length) picker.setHint("No subagents in this chat yet.");
      return;
    }
    const next = Boolean(open);
    if (next === S.agentsOpen) {
      if (next) { syncAgentsUi(); turns.renderQueue(); picker.renderPickerButton(); context.syncContextMeter(); }
      return;
    }
    S.agentsOpen = next;
    if (next) {
      picker.closePicker();
      perms.setPermsOpen(false);
      S.mainScroll = S.thread ? { top: S.thread.scrollTop, stick: S.stickToBottom } : null;
      overlays.overlayPush("agent");
      if (refresh) view.refreshAgents();
      if (syncView) net.sendSyncView(S.agentViewId);
      if (S.agentRun) view.pollAgentView();
    } else {
      resetAgentView();
      // Progress for a hidden view is discarded; stop the server streaming it.
      if (syncView) net.sendSyncView("");
      S.agentViewId = "";
      S.agentRun = null;
      S.agentMsgState = null;
      S.agentViewFailCount = 0;
      overlays.overlayDrop("agent");
      if (refresh) view.refreshAgents();
    }
    syncAgentsUi();
    syncAgentLiveDock();
    // The queue, the picker and the context meter show the agent on screen.
    turns.renderQueue();
    picker.renderPickerButton();
    context.syncContextMeter();
    if (!next && S.thread) {
      const saved = S.mainScroll;
      S.mainScroll = null;
      if (!saved || saved.stick) {
        S.stickToBottom = true;
        transcript.scrollThread();
      } else {
        transcript.pauseThreadFollow();
        S.thread.scrollTop = saved.top;
        S.lastThreadScrollTop = S.thread.scrollTop;
      }
      transcript.syncLatest();
    }
    composer.scheduleFitChatBar();
  }

    // `load` false: the caller reads the new thread's agents itself, or its
  // snapshot proved there are none (sidebar/threads.js).
  function resetAgents(load = true) {
    // A new thread keeps its own scroll, not the one saved for the old thread.
    S.mainScroll = null;
    resetAgentView(true);
    S.agentLifecycle.clear();
    S.agentLifecycleEpoch += 1;
    S.agentsRefreshAgain = false;
    S.agentsRows = [];
    S.agentsLoadedFor = "";
    S.agentsFold = null;
    S.jobsRows = [];
    S.completedJobs.clear();
    if (S.agentsOpen) setAgentsOpen(false, { refresh: false });
    else {
      net.sendSyncView("");
      S.agentViewId = "";
      S.agentRun = null;
      S.agentMsgState = null;
      S.agentViewFailCount = 0;
    }
    jobs.renderJobsList();
    S.agentsFailCount = 0;
    syncAgentsUi();
    if (load) view.refreshAgents();
  }

  return {
    agentResumeAvailable,
    agentStatusText,
    leaveFinishedAgent,
    renderAgentHead,
    renderAgentsList,
    resetAgents,
    setAgentsFold,
    setAgentsOpen,
    syncWorkStrip,
    syncAgentLiveDock,
    syncAgentsUi,
    agentActivitySummary,
    agentDurationSeconds,
    agentModelParts,
    agentIsStalled,
    agentLive,
    agentQuietSeconds,
    compactionMarkerText,
  };
}

export { agentActivitySummary, agentDurationSeconds, agentIsStalled, agentModelParts, agentLive, agentQuietSeconds, compactionMarkerText, waitingText };
