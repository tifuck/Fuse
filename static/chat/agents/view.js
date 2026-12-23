// Agent detail view: show, poll, meter, scroll pinning.
import { S } from '../state.js';
import { fromHtml } from '../core.js';
import { muteScroll } from '../transcript/follow.js';

let _agentViewQueued = false;
// Reads of the open subagent in the order they started: a slow earlier one
// never puts its older history over a later one's.
let readsStarted = 0;
let readShown = 0;

// A timer poll of the agents list waits while the open thread's agent events
// keep coming (each lifecycle event reads the list itself), unless the rows
// are this old: their tool counts come only from a read.
const AGENTS_QUIET_MS = 3000;
const AGENTS_STALE_MS = 6000;

export function createView(ctx) {
  const { artifacts, context, images, jobs, live: agentLiveUi, net, overlays, picker, sync, traces, transcript, turns, ui } = ctx;
    function scheduleAgentView() {
    if (_agentViewQueued) return;
    _agentViewQueued = true;
    requestAnimationFrame(() => {
      _agentViewQueued = false;
      renderAgentView();
    });
  }

    function agentSeedArticle(item, index) {
    // Same renderers as the main chat so every styling/behavior tweak
    // (tool timelines, themes, bubbles) applies here automatically.
    if (item.role === "marker" || item.kind === "compaction" || item.compaction) {
      return fromHtml(ui.markerTurnHtml("Context compacted", item.summary || item.content || ""));
    }
    if (item.role === "user") {
      // The negative index keeps its attachment buttons from addressing a
      // main-chat message.
      const article = ui.renderUser({
        role: "user",
        content: String(item.content || ""),
        auto: Boolean(item.auto),
        autoSteps: Array.isArray(item.autoSteps) ? item.autoSteps : null,
        attachments: Array.isArray(item.attachments) ? item.attachments : [],
        fromParent: Boolean(item.fromParent),
        pending: Boolean(item.pending),
      }, -2 - index);
      // What a subagent was sent stays sent.
      article.querySelectorAll?.("[data-remove-attachment]").forEach((btn) => btn.remove());
      return article;
    }
    return ui.renderAssistant(
      {
        id: item.id || ("agent-seed-" + index),
        role: "assistant",
        content: String(item.content || ""),
        reasoning: String(item.reasoning || ""),
        error: String(item.error || ""),
        usage: item.usage || null,
        tools: Array.isArray(item.tools) ? item.tools : [],
        segments: Array.isArray(item.segments) ? item.segments : undefined,
        notice: item.notice || "",
        elapsedMs: item.elapsedMs ?? null,
        stopped: Boolean(item.stopped),
        model: item.model || "",
        noActions: true,
      },
      false,
    );
  }

    // Mirrors chat_views._display_slice with only a start mark (UTF-16 offsets).
  function liveLegTail(msg, start) {
    const first = (start.segments || 0) - 1;
    const segments = Array.isArray(msg.segments) ? msg.segments.flatMap((seg, index) => {
      if (index < first) return [];
      const part = { ...seg };
      if (index === first) {
        if (!("text" in part)) return [];
        part.text = part.text.slice(start.tail || 0);
      }
      return !("text" in part) || part.text ? [part] : [];
    }) : undefined;
    return {
      content: (msg.content || "").slice(start.content || 0),
      reasoning: (msg.reasoning || "").slice(start.reasoning || 0),
      tools: (msg.tools || []).slice(start.tools || 0),
      segments,
    };
  }

    function restoreAgentScroll(wasAtBottom, savedTop) {
    if (!S.agentLogEl) return;
    if (!wasAtBottom) {
      if (S.agentFollowFrame) cancelAnimationFrame(S.agentFollowFrame);
      S.agentFollowFrame = 0;
      muteScroll("agentIgnoreScroll");
      S.agentLogEl.scrollTop = savedTop;
      return;
    }
    S.agentStick = true;
    if (S.agentFollowFrame) cancelAnimationFrame(S.agentFollowFrame);
    S.agentFollowFrame = 0;
    pinAgentLog();
  }

    // A subagent's transcript follows its end the way the main one does: the
  // view moves with the content in the same frame, never a few frames behind.
  function pinAgentLog() {
    if (!S.agentStick || !S.agentLogEl || !S.agentsOpen) return;
    muteScroll("agentIgnoreScroll");
    S.agentLogEl.scrollTop = Math.max(0, S.agentLogEl.scrollHeight - S.agentLogEl.clientHeight);
    S.agentTailInitialized = true;
  }

    function renderAgentView() {
    if (!S.agentRun || !S.agentLogEl || !S.agentBodyEl) return;
    if ([...S.toolMotions.keys()].some(owner => S.agentBodyEl.contains(owner))) { S.pendingAgentPaint = true; return; }
    if (S.toolGestureOwner && S.agentBodyEl.contains(S.toolGestureOwner)) { S.pendingAgentPaint = true; return; }
    agentLiveUi.renderAgentHead();
    agentLiveUi.renderAgentsList();
    picker.syncAgentPicker();
    const live = agentLiveUi.agentLive(S.agentRun.status);
    const wasAtBottom = S.agentStick;
    const savedTop = S.agentLogEl.scrollTop;
    const savedPeeks = new Map(
      [...S.agentBodyEl.querySelectorAll("[data-reason-preview]")].map((el) => [
        el.getAttribute("data-reason-preview"),
        ui.thinkingPosition(el),
      ])
    );
    // Arm before mutating: clearing the log clamps scrollTop and fires a
    // scroll event that must not flip agentStick back on.
    muteScroll("agentIgnoreScroll");
    const raw = S.agentRun.message || {};
    const id = S.agentRun.message_id;
    S.agentMsgState = S.agentMsgState && S.agentMsgState.id === id ? S.agentMsgState : { id, role: "assistant", noActions: true };
    Object.assign(S.agentMsgState, {
      content: raw.content || "",
      reasoning: raw.reasoning || "",
      error: raw.error || "",
      usage: raw.usage || null,
      tools: Array.isArray(raw.tools) ? raw.tools : [],
      segments: Array.isArray(raw.segments) ? raw.segments : undefined,
      notice: raw.notice || "",
      stopped: Boolean(raw.stopped),
      // Without it the live clock fell back to another run's start time.
      elapsedMs: raw.elapsedMs ?? null,
    });
    // Before compaction prunes the traces: the list the child works from.
    transcript.latestTodoState(S.agentMsgState);
    // Output before the last delivered parent follow-up is history above it.
    if (S.agentRun.live_start) Object.assign(S.agentMsgState, liveLegTail(S.agentMsgState, S.agentRun.live_start));
    const seed = Array.isArray(S.agentRun.messages) ? S.agentRun.messages : [];
    // A subagent's own background-command handoffs fold into step rows here
    // exactly as the thread's auto wake rows do, instead of a raw report blob.
    traces.foldAutoCommandResults(seed);
    const lastCompaction = seed.findLastIndex((item) => item && (item.compaction || item.kind === "compaction"));
    // A user row after the marker opens a later leg (a resume): its live
    // bubble never held the tools from before that handoff.
    if (lastCompaction >= 0 && !seed.slice(lastCompaction + 1).some((item) => item && item.role === "user")) {
      // The seed is the post-handoff provider transcript. A live bubble that
      // still lists tools from before that handoff is not part of the session.
      const kept = new Set();
      seed.forEach((item) => (item.tools || []).forEach((tool) => tool && tool.id && kept.add(tool.id)));
      const handoffAt = (S.agentMsgState.segments || []).findLastIndex((part) => part && part.type === "marker" && part.kind !== "prune" && part.summary);
      if (handoffAt >= 0) {
        S.agentMsgState.segments = S.agentMsgState.segments.slice(handoffAt);
        const liveIds = new Set(S.agentMsgState.segments.filter((part) => part && part.type === "tool" && part.id).map((part) => part.id));
        S.agentMsgState.tools = (S.agentMsgState.tools || []).filter((tool) => tool && liveIds.has(tool.id));
      } else if (kept.size) {
        S.agentMsgState.tools = (S.agentMsgState.tools || []).filter((tool) => tool && kept.has(tool.id));
        if (Array.isArray(S.agentMsgState.segments)) {
          S.agentMsgState.segments = S.agentMsgState.segments.filter((part) => !part || part.type !== "tool" || kept.has(part.id));
        }
      } else {
        S.agentMsgState.tools = [];
        if (Array.isArray(S.agentMsgState.segments)) {
          S.agentMsgState.segments = S.agentMsgState.segments.filter((part) => part && part.type !== "tool");
        }
      }
    }
    // Historical rows can receive corrected status/output. Include their
    // contents so an unchanged identity cannot leave stale details mounted.
    const seedSig = seed.map((item) => {
      if (!item || typeof item !== "object") return "";
      return JSON.stringify(item);
    }).join("\u001e");
    let article = S.agentBodyEl.querySelector("[data-agent-current]");
    const sameRun = article && article.dataset.messageId === String(id || "");
    if (!article || !sameRun) {
      ui.disposeThinking(S.agentBodyEl);
      S.agentBodyEl.innerHTML = "";
      seed.forEach((item, index) => S.agentBodyEl.appendChild(agentSeedArticle(item, index)));
      article = ui.renderAssistant(S.agentMsgState, live);
      article.dataset.messageId = id || "";
      article.dataset.agentCurrent = "true";
      S.agentBodyEl.appendChild(article);
      S.agentBodyEl._seedSig = seedSig;
      S.agentBodyEl._waitingSig = "";
    } else {
      if (S.agentBodyEl._seedSig !== seedSig) {
        const prior = S.agentBodyEl._seedSig ? S.agentBodyEl._seedSig.split("\u001e") : [];
        const grown = seedSig.startsWith(S.agentBodyEl._seedSig) && seed.length >= prior.length;
        if (!grown) {
          [...S.agentBodyEl.children].forEach((node) => { if (node !== article) { ui.disposeThinking(node); node.remove(); } });
          seed.forEach((item, index) => S.agentBodyEl.insertBefore(agentSeedArticle(item, index), article));
          S.agentBodyEl._waitingSig = "";
        } else {
          seed.slice(prior.length).forEach((item, offset) => {
            S.agentBodyEl.insertBefore(agentSeedArticle(item, prior.length + offset), article);
          });
        }
        S.agentBodyEl._seedSig = seedSig;
      }
      ui.updateAssistant(article, S.agentMsgState, live);
    }
    // What the main agent sent and the subagent has not read yet comes after
    // all it has done so far.
    const waiting = S.agentRun.waiting || [];
    const waitingSig = JSON.stringify(waiting);
    if (S.agentBodyEl._waitingSig !== waitingSig) {
      while (article.nextSibling) article.nextSibling.remove();
      waiting.forEach((item, index) => S.agentBodyEl.appendChild(agentSeedArticle(item, seed.length + index)));
      S.agentBodyEl._waitingSig = waitingSig;
    }
    // A poll rebuilds every node, so carry live think previews over: pinned
    // ones stay glued to the newest line, scrolled-up ones keep their spot.
    article.querySelectorAll("[data-reason-preview]").forEach((el) => {
      const saved = savedPeeks.get(el.getAttribute("data-reason-preview"));
      if (saved && !saved.pinned) { ui.stopThinkingFollow(el); el.scrollTop = saved.top; }
      else if (el._thinking?.follow) ui.followThinking(el, !saved?.initialized);
    });
    restoreAgentScroll(wasAtBottom, savedTop);
    agentLiveUi.leaveFinishedAgent(false);
    agentLiveUi.syncAgentLiveDock();
    images.sync();
    artifacts.syncToggle();
    context.syncContextMeter();
    if (transcript.agentClockLive()) transcript.startLiveClock();
  }

    async function showAgent(id) {
    if (!id) { closeAgentView(); return; }
    // Clicking the open child again re-reads it.
    if (S.agentsOpen && S.agentViewId === id) { pollAgentView(); return; }
    const gen = ++S.agentsViewGen;
    S.agentPollAgain = false;
    S.agentLastEventAt = 0;
    S.agentViewId = id;
    net.sendSyncView(id);
    S.agentRun = null;
    S.agentMsgState = null;
    S.agentPendingEvents = [];
    S.agentViewFailCount = 0;
    S.agentWatchedBusy = "";
    S.agentStick = true;
    S.agentTailInitialized = false;
    if (S.agentFollowFrame) cancelAnimationFrame(S.agentFollowFrame);
    S.agentFollowFrame = 0;
    if (S.agentBodyEl) { ui.disposeThinking(S.agentBodyEl); S.agentBodyEl.innerHTML = ""; }
    if (S.agentLogEl) S.agentLogEl.scrollTop = 0;
    const errorBox = S.root.querySelector("[data-agent-error]");
    if (errorBox) errorBox.hidden = true;
    agentLiveUi.setAgentsOpen(true, { syncView: false });
    agentLiveUi.syncAgentLiveDock();
    const read = ++readsStarted;
    try {
      const run = await net.api("/chat/runs/" + encodeURIComponent(id));
      if (gen !== S.agentsViewGen || read < readShown) return;
      readShown = read;
      S.agentViewFailCount = 0;
      acceptAgentSnapshot(run);
      renderAgentView();
    } catch (error) {
      // A poll may have opened it meanwhile.
      if (gen !== S.agentsViewGen || String(S.agentRun?.id) === id) return;
      S.agentViewFailCount = 3;
      sync.showFailure("Could not open subagent", error);
      markAgentViewUnavailable(error);
    }
  }

    function markAgentViewUnavailable(error) {
    const errorBox = S.root.querySelector("[data-agent-error]");
    if (errorBox) {
      errorBox.hidden = false;
      errorBox.querySelector("[data-agent-error-text]").textContent = `Could not open subagent: ${error?.message || "Request failed."}`;
    }
    agentLiveUi.syncAgentLiveDock();
  }

    async function pollAgentView() {
    if (!S.agentViewId || !S.agentsOpen) return;
    const id = S.agentViewId;
    const gen = S.agentsViewGen;
    if (S.agentPollRequest?.id === id && S.agentPollRequest.gen === gen) { S.agentPollAgain = true; return; }
    const ticket = S.agentPollRequest = { id, gen };
    const read = ++readsStarted;
    try {
      const run = await net.api("/chat/runs/" + encodeURIComponent(id));
      if (id !== S.agentViewId || gen !== S.agentsViewGen || !S.agentsOpen || read < readShown) return;
      readShown = read;
      S.agentViewFailCount = 0;
      const next = agentLiveUi.agentLive(run.status);
      if (!acceptAgentSnapshot(run)) return;
      const errorBox = S.root.querySelector("[data-agent-error]");
      if (errorBox) errorBox.hidden = true;
      renderAgentView();
      if (!next) refreshAgents();
    } catch (error) {
      if (id !== S.agentViewId || gen !== S.agentsViewGen || !S.agentsOpen) return;
      S.agentViewFailCount += 1;
      if (S.agentViewFailCount >= 3) markAgentViewUnavailable(error);
    } finally {
      if (S.agentPollRequest === ticket) {
        S.agentPollRequest = null;
        if (S.agentPollAgain) { S.agentPollAgain = false; if (id === S.agentViewId && gen === S.agentsViewGen && S.agentsOpen) pollAgentView(); }
      }
    }
  }

    function acceptAgentSnapshot(run) {
    if (!Number.isSafeInteger(run.event_cursor)) throw new Error("Subagent snapshot is missing its event cursor.");
    // Undelivered messages are not history: the user's wait in the composer's
    // queue, the main agent's below the live reply (renderAgentView).
    if (Array.isArray(run.messages)) {
      const held = run.messages.filter((item) => item?.pending);
      run.waiting = held.filter((item) => item.fromParent);
      run.queue = held.filter((item) => !item.fromParent).map((item) => ({ id: item.followup, text: item.content, attachments: item.attachments || [], taken: item.taken }));
      run.messages = run.messages.filter((item) => !item?.pending);
    }
    if (S.agentRun?.id === run.id && run.event_cursor < (S.agentRun.restarted || S.agentRun.event_cursor || 0)) {
      // Its reply is behind the patches this view holds, but its history and
      // queue are current: a message queued or delivered mid-stream shows now.
      if (!run.queue || run.message_id !== S.agentRun.message_id) return false;
      Object.assign(S.agentRun, { messages: run.messages, live_start: run.live_start, queue: run.queue, waiting: run.waiting });
      turns.renderQueue();
      return true;
    }
    S.agentRun = run;
    turns.renderQueue();
    if (S.agentRun.message) S.agentRun.message._activity = run.activity || null;
    // The snapshot's own replay covers patches up to the live cursor; events
    // queued since the panel opened follow (duplicates fail the cursor check).
    const events = [...(run.replay || []), ...S.agentPendingEvents].sort((a, b) => a.id - b.id);
    S.agentPendingEvents = [];
    for (const event of events) {
      if (event.payload?.run_id === run.id && event.id > S.agentRun.event_cursor) {
        // Past a restart the patches belong to a reply this snapshot lacks (sync/stream.js).
        if (S.agentRun.restarted) { S.agentPendingEvents.push(event); continue; }
        if (["agent.started", "agent.resumed"].includes(event.type)) S.agentRun.restarted = event.id;
        sync.applyProgressPayload(S.agentRun.message, event.payload, true);
        if (event.payload.status) S.agentRun.status = event.payload.status;
        else if (["agent.started", "agent.resumed"].includes(event.type)) S.agentRun.status = "queued";
        else if (event.type === "agent.progress" && S.agentRun.status === "queued") S.agentRun.status = "running";
        if (event.payload.cancel_requested != null) S.agentRun.cancel_requested = event.payload.cancel_requested;
        else if (event.type === "agent.resumed") S.agentRun.cancel_requested = false;
        S.agentRun.event_cursor = event.id;
      }
    }
    traces.reconcileBgTraces([...S.jobsRows, ...S.completedJobs.values()], false);
    return true;
  }

    // When the last read of this view's agents started.
  let agentsReadAt = { tid: "", gen: 0, at: 0 };

    // Every read of the subagents comes here: socket events, the strip's
  // clock, chat.js's polls. One at a time; a call during one runs once after
  // it. The same request (/work) brings the background commands, unless a
  // read of them is in flight already (jobs.jobsRead). A timer poll
  // ({ poll: true }) also skips while a read is in flight or while the socket
  // delivers this thread's agent events (AGENTS_QUIET_MS).
  async function refreshAgents(opts) {
    if (!S.currentId) {
      S.agentsRows = [];
      S.jobsRows = [];
      S.agentsRequest = null;
      jobs.renderJobsList();
      agentLiveUi.syncAgentsUi();
      return;
    }
    const tid = S.currentId;
    const gen = S.generation;
    const flying = S.agentsRequest?.tid === tid && S.agentsRequest.gen === gen;
    if (opts?.poll) {
      const read = agentsReadAt.tid === tid && agentsReadAt.gen === gen ? agentsReadAt.at : 0;
      if (flying || (net.isLive() && Date.now() - (S.agentEventAt || 0) < AGENTS_QUIET_MS && Date.now() - read < AGENTS_STALE_MS)) return;
    }
    if (flying) { S.agentsRefreshAgain = true; return; }
    const ticket = S.agentsRequest = { tid, gen };
    agentsReadAt = { tid, gen, at: Date.now() };
    const epoch = S.agentLifecycleEpoch;
    const work = jobs.jobsRead();
    let data = null;
    try {
      data = await net.api("/chat/threads/" + encodeURIComponent(tid) + "/work?" + (work ? work.query : "jobs=0"));
      if (tid !== S.currentId || gen !== S.generation) return;
      if (epoch !== S.agentLifecycleEpoch) { S.agentsRefreshAgain = true; return; }
      S.agentsFailCount = 0;
      const priorWork = new Map(S.agentsRows.map((row) => [String(row.id), row]));
      S.agentsRows = Array.isArray(data.agents) ? data.agents : [];
      S.agentsLoadedFor = tid;
      const receivedAt = Date.now();
      S.agentsRows.forEach(row => {
        // (work_ms, _workAt) is one pair: shift the stamp by the base's jump
        // instead of re-stamping, so the dock clock never sawtooths back when
        // work_ms accrues slower than wall time. Only within one live stretch:
        // a stamp kept from an idle row would count the idle gap once it runs.
        const prior = priorWork.get(String(row.id));
        row._workAt = prior && prior.work_live && row.work_live && Number.isFinite(prior._workAt) && Number.isFinite(Number(prior.work_ms)) && Number.isFinite(Number(row.work_ms))
          ? prior._workAt + (Number(row.work_ms) - Number(prior.work_ms)) : receivedAt;
        S.agentLifecycle.set(String(row.id), row);
      });
      traces.reconcileAgentTraces(S.agentsRows, true);
      traces.settleOrphanTraces(["spawn_subagent"], S.agentsRows);
      agentLiveUi.syncAgentsUi();
    } catch {
      if (tid === S.currentId && gen === S.generation) S.agentsFailCount += 1;
    } finally {
      // The commands do not wait on the lifecycle epoch.
      if (work) jobs.acceptJobs(work, data);
      if (S.agentsRequest === ticket) {
        S.agentsRequest = null;
        if (S.agentsRefreshAgain) { S.agentsRefreshAgain = false; refreshAgents(); }
      }
    }
  }

    // The user's message to a subagent: a live one takes it at its next step,
  // a finished one continues its session with it (app/chat_children.message_child).
  async function messageAgent(id, text, attachments) {
    await net.api("/chat/runs/" + encodeURIComponent(id) + "/message", { method: "POST", body: JSON.stringify({ text, attachments }) });
    if (S.agentsOpen && S.agentViewId === id) await pollAgentView();
    refreshAgents();
  }

    // Back to the main agent's transcript.
  function closeAgentView() {
    net.sendSyncView("");
    if (!S.agentViewId && !S.agentsOpen) return;
    agentLiveUi.setAgentsOpen(false);
  }

  return {
    acceptAgentSnapshot,
    agentSeedArticle,
    closeAgentView,
    messageAgent,
    pinAgentLog,
    pollAgentView,
    refreshAgents,
    renderAgentView,
    restoreAgentScroll,
    scheduleAgentView,
    showAgent,
  };
}
