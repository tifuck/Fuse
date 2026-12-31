// Agent detail view: show, poll, meter, scroll pinning.
import { S } from '../state.js';
import { fromHtml } from '../core.js';
import { muteScroll } from '../transcript/follow.js';
import { createSnapshotCache } from '../snapshots.js';
import { messageProjectionKey } from '../traces/rows.js';

let _agentViewQueued = false;
const previews = createSnapshotCache({ entries: 4, chars: 4_000_000 });
let historyObserver;
let loadingTimer;
let loadingLabel;

function clearLoading() {
  clearTimeout(loadingTimer);
  loadingLabel?.remove();
  loadingLabel = null;
  S.agentBodyEl?.removeAttribute("aria-busy");
}

export function resetAgentView(clearCache = false) {
  S.agentsViewGen += 1;
  S.agentPollRequest?.controller.abort();
  S.agentPollRequest = null;
  S.agentPollAgain = false;
  S.agentPendingEvents = [];
  historyObserver?.disconnect();
  clearLoading();
  if (clearCache) previews.clear();
}

// A timer poll of the agents list waits while the open thread's agent events
// keep coming (each lifecycle event reads the list itself), unless the rows
// are this old: their tool counts come only from a read.
const AGENTS_QUIET_MS = 3000;
const AGENTS_STALE_MS = 6000;

export function createView(ctx) {
  const { artifacts, context, images, jobs, live: agentLiveUi, net, overlays, picker, sync, traces, transcript, turns, ui } = ctx;
  function scheduleAgentView({ tracesChanged = false } = {}) {
    if (tracesChanged) previews.drop(S.agentViewId);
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
        id: item.id || ("agent-seed-user-" + index),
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

  // Snapshots and in-place trace corrections (traces/merge.js) give the
  // seed a new array. Streaming the live reply leaves this work untouched.
  const seeds = new WeakMap();
  function prepareSeed(seed, cached = null) {
    if (seeds.has(seed)) return seeds.get(seed);
    if (!cached) traces.foldAutoCommandResults(seed);
    const last = seed.findLastIndex(item => item.compaction || item.kind === "compaction");
    let kept = null;
    // A user row after a marker opens a later leg (a resume).
    if (last >= 0 && !seed.slice(last + 1).some(item => item.role === "user")) {
      kept = new Set();
      seed.forEach(item => (item.tools || []).forEach(tool => tool?.id && kept.add(tool.id)));
    }
    const info = { kept, signatures: cached || seed.map(item => JSON.stringify(item)) };
    seeds.set(seed, info);
    return info;
  }

  function hydrate(shells) {
    const ready = shells.filter(shell => shell.parentNode === S.agentBodyEl);
    if (!ready.length || !S.agentsOpen) return;
    const log = S.agentLogEl;
    const top = log.scrollTop;
    const edge = log.getBoundingClientRect().top;
    const above = ready.filter(shell => shell.getBoundingClientRect().bottom <= edge);
    const anchor = above.at(-1);
    const before = anchor?.getBoundingClientRect().bottom;
    let replacement;
    for (const shell of ready) {
      historyObserver.unobserve(shell);
      const article = agentSeedArticle(shell._item, shell._index);
      if (shell === anchor) replacement = article;
      shell.replaceWith(article);
    }
    if (S.agentStick) pinAgentLog();
    else if (replacement) restoreAgentScroll(false, top + replacement.getBoundingClientRect().bottom - before);
  }

  function historyArticle(item, index, length) {
    // Keep job targets mounted: clicking a command jumps straight to its row.
    if (index >= length - 8 || item.role !== "assistant" || item.compaction || item.kind === "compaction" ||
        item.tools?.some(traces.executionIdentity) || typeof IntersectionObserver !== "function") return agentSeedArticle(item, index);
    historyObserver ||= new IntersectionObserver(entries => {
      hydrate(entries.filter(entry => entry.isIntersecting).map(entry => entry.target));
    }, { root: S.agentLogEl, rootMargin: "600px 0px" });
    const shell = fromHtml(ui.deferredShellHtml());
    shell._item = item;
    shell._index = index;
    shell.querySelector("[data-load-earlier]")?.addEventListener("click", () => hydrate([shell]));
    historyObserver.observe(shell);
    return shell;
  }

  function renderAgentView(preview = null) {
    const run = preview || S.agentRun;
    if (!run || !S.agentLogEl || !S.agentBodyEl) return;
    if ([...S.toolMotions.keys()].some(owner => S.agentBodyEl.contains(owner))) { S.pendingAgentPaint = true; return; }
    if (S.toolGestureOwner && S.agentBodyEl.contains(S.toolGestureOwner)) { S.pendingAgentPaint = true; return; }
    if (!preview) {
      agentLiveUi.renderAgentHead();
      agentLiveUi.renderAgentsList();
      picker.syncAgentPicker();
    }
    const live = agentLiveUi.agentLive(run.status);
    const wasAtBottom = S.agentStick;
    const savedTop = S.agentLogEl.scrollTop;
    let article = S.agentBodyEl._current;
    const savedPeeks = new Map(
      [...(article?.querySelectorAll("[data-reason-preview]") || [])].map((el) => [
        el.getAttribute("data-reason-preview"),
        ui.thinkingPosition(el),
      ])
    );
    // Arm before mutating: clearing the log clamps scrollTop and fires a
    // scroll event that must not flip agentStick back on.
    muteScroll("agentIgnoreScroll");
    const raw = run.message || {};
    const id = run.message_id;
    const msg = S.agentMsgState && S.agentMsgState.id === id ? S.agentMsgState : { id, role: "assistant", noActions: true };
    if (!preview) S.agentMsgState = msg;
    Object.assign(msg, {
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
    transcript.latestTodoState(msg);
    // Output before the last delivered parent follow-up is history above it.
    if (run.live_start) Object.assign(msg, liveLegTail(msg, run.live_start));
    const seed = Array.isArray(run.messages) ? run.messages : [];
    const { kept, signatures } = prepareSeed(seed);
    if (kept) {
      // The seed is the post-handoff provider transcript. A live bubble that
      // still lists tools from before that handoff is not part of the session.
      const handoffAt = (msg.segments || []).findLastIndex((part) => part && part.type === "marker" && part.kind !== "prune" && part.summary);
      if (handoffAt >= 0) {
        msg.segments = msg.segments.slice(handoffAt);
        const liveIds = new Set(msg.segments.filter((part) => part && part.type === "tool" && part.id).map((part) => part.id));
        msg.tools = (msg.tools || []).filter((tool) => tool && liveIds.has(tool.id));
      } else if (kept.size) {
        msg.tools = (msg.tools || []).filter((tool) => tool && kept.has(tool.id));
        if (Array.isArray(msg.segments)) {
          msg.segments = msg.segments.filter((part) => !part || part.type !== "tool" || kept.has(part.id));
        }
      } else {
        msg.tools = [];
        if (Array.isArray(msg.segments)) {
          msg.segments = msg.segments.filter((part) => part && part.type !== "tool");
        }
      }
    }
    const body = S.agentBodyEl;
    if (!article || article.dataset.messageId !== String(id || "")) {
      historyObserver?.disconnect();
      ui.disposeThinking(body);
      article = body._current = ui.renderAssistant(msg, live);
      article.dataset.messageId = id || "";
      article.dataset.agentCurrent = "true";
      body.replaceChildren(article);
      body._seedSig = [];
      body._seedProj = [];
      body._waitingSig = "";
    } else ui.updateAssistant(article, msg, live);

    // Keep mounted rows (and disclosures) when a snapshot appends history or
    // corrects just one call's output under the same message id. A later turn,
    // the live reply included, can also end work an earlier one shows.
    const prior = body._seedSig;
    const projections = seed.map(item => messageProjectionKey(item, S));
    const moved = i => projections[i] !== body._seedProj[i];
    if (prior !== signatures || projections.some((_, i) => moved(i))) {
      const rows = [...body.children];
      for (let i = 0; i < Math.max(prior.length, signatures.length); i++) {
        if (signatures[i] === prior[i] && !moved(i)) continue;
        if (i < seed.length) body.insertBefore(historyArticle(seed[i], i, seed.length), i < prior.length ? rows[i] : article);
        if (i < prior.length) {
          historyObserver?.unobserve(rows[i]);
          ui.disposeThinking(rows[i]);
          rows[i].remove();
        }
      }
      body._seedSig = signatures;
      body._seedProj = projections;
    }
    // What the main agent sent and the subagent has not read yet comes after
    // all it has done so far.
    const waiting = run.waiting || [];
    const waitingSig = run._waitingSig ??= JSON.stringify(waiting);
    if (S.agentBodyEl._waitingSig !== waitingSig) {
      while (article.nextSibling) article.nextSibling.remove();
      waiting.forEach((item, index) => S.agentBodyEl.appendChild(agentSeedArticle(item, seed.length + index)));
      S.agentBodyEl._waitingSig = waitingSig;
    }
    // Carry live think previews over an update: pinned
    // ones stay glued to the newest line, scrolled-up ones keep their spot.
    article.querySelectorAll("[data-reason-preview]").forEach((el) => {
      const saved = savedPeeks.get(el.getAttribute("data-reason-preview"));
      if (saved && !saved.pinned) { ui.stopThinkingFollow(el); el.scrollTop = saved.top; }
      else if (el._thinking?.follow) ui.followThinking(el, !saved?.initialized);
    });
    restoreAgentScroll(wasAtBottom, savedTop);
    if (preview) return;
    if (body.inert) body.inert = false;
    agentLiveUi.leaveFinishedAgent(false);
    agentLiveUi.syncAgentLiveDock();
    // Text deltas do not change the header's image and artifact lists.
    const media = msg.tools.filter(tool => tool?.image || tool?.name?.endsWith("_artifact"));
    if (prior !== signatures || media.length !== body._media?.length || media.some((tool, i) => tool !== body._media[i])) {
      body._media = media;
      images.sync();
      artifacts.syncToggle();
    }
    context.syncContextMeter();
    if (transcript.agentClockLive()) transcript.startLiveClock();
  }

  async function showAgent(id) {
    if (!id) { closeAgentView(); return; }
    if (S.agentsOpen && S.agentViewId === id) return pollAgentView({ poll: true });
    resetAgentView();
    S.agentLastEventAt = 0;
    S.agentViewId = id;
    net.sendSyncView(id);
    S.agentRun = null;
    S.agentMsgState = null;
    S.agentViewFailCount = 0;
    S.agentWatchedBusy = "";
    S.agentStick = true;
    S.agentTailInitialized = false;
    if (S.agentFollowFrame) cancelAnimationFrame(S.agentFollowFrame);
    S.agentFollowFrame = 0;
    if (S.agentBodyEl) {
      ui.disposeThinking(S.agentBodyEl);
      S.agentBodyEl.replaceChildren();
      S.agentBodyEl._current = null;
      S.agentBodyEl.inert = false;
    }
    if (S.agentLogEl) S.agentLogEl.scrollTop = 0;
    const errorBox = S.root.querySelector("[data-agent-error]");
    if (errorBox) errorBox.hidden = true;
    agentLiveUi.setAgentsOpen(true, { syncView: false });
    agentLiveUi.syncAgentLiveDock();
    // A cached transcript is only a preview. Even the same cursor can hide
    // a resume, a new queue or changed command output. Always read afresh.
    const cached = previews.get(id);
    const opening = pollAgentView({ opening: true });
    if (cached && S.agentBodyEl) {
      const row = S.agentLifecycle.get(id) || S.agentsRows.find(row => String(row.id) === id);
      const preview = JSON.parse(cached.lines[0]);
      if (row && row.status === preview.status && row.updated_at === preview.updated_at &&
          row.resume_count === preview.resume_count && !S.jobsRows.some(job => job.agent_run_id === id)) {
        const signatures = cached.lines.slice(1);
        preview.messages = signatures.map(line => JSON.parse(line));
        prepareSeed(preview.messages, signatures);
        S.agentBodyEl.inert = true;
        renderAgentView(preview);
      }
    }
    if (S.agentBodyEl && !S.agentBodyEl.firstChild) {
      loadingTimer = setTimeout(() => {
        S.agentBodyEl.setAttribute("aria-busy", "true");
        loadingLabel = document.createElement("p");
        loadingLabel.setAttribute("role", "status");
        S.agentBodyEl.before(loadingLabel);
        loadingLabel.textContent = "Loading subagent…";
      }, 150);
    }
    return opening;
  }

    function markAgentViewUnavailable(error) {
    const errorBox = S.root.querySelector("[data-agent-error]");
    if (errorBox) {
      errorBox.hidden = false;
      errorBox.querySelector("[data-agent-error-text]").textContent = `Could not open subagent: ${error?.message || "Request failed."}`;
    }
    agentLiveUi.syncAgentLiveDock();
  }

  async function pollAgentView({ poll = false, opening = false } = {}) {
    if (!S.agentViewId || !S.agentsOpen) return;
    const id = S.agentViewId;
    const flying = S.agentPollRequest;
    if (flying) {
      if (poll) return;
      // A lifecycle event or mutation invalidates the opening read. Replace
      // it once, then coalesce further changes into one trailing read.
      if (!flying.opening) { S.agentPollAgain = true; return; }
      flying.controller.abort();
    }
    previews.drop(id);
    const controller = new AbortController();
    const ticket = S.agentPollRequest = { opening, controller };
    try {
      const run = await net.api("/chat/runs/" + encodeURIComponent(id), { signal: controller.signal });
      if (S.agentPollRequest !== ticket) return;
      S.agentViewFailCount = 0;
      if (!acceptAgentSnapshot(run)) return;
      const errorBox = S.root.querySelector("[data-agent-error]");
      if (errorBox) errorBox.hidden = true;
      clearLoading();
      renderAgentView();
      if (!agentLiveUi.agentLive(run.status)) {
        if (!opening) refreshAgents();
        if (run === S.agentRun && !run.restarted && !run.queue?.length && !run.waiting?.length && !S.agentPollAgain &&
            !S.jobsRows.some(job => job.agent_run_id === id)) {
          // The signatures are already immutable JSON, one line per history row.
          const { message, message_id, live_start, status, updated_at, resume_count } = run;
          const head = JSON.stringify({ message, message_id, live_start, status, updated_at, resume_count });
          previews.put(id, [head, ...prepareSeed(run.messages || []).signatures], run.event_cursor);
        }
      }
    } catch (error) {
      if (S.agentPollRequest !== ticket) return;
      if (!S.agentRun) {
        clearLoading();
        if (S.agentBodyEl?.inert) {
          ui.disposeThinking(S.agentBodyEl);
          S.agentBodyEl.replaceChildren();
          S.agentBodyEl.inert = false;
        }
        S.agentViewFailCount = 3;
        sync.showFailure("Could not open subagent", error);
      } else S.agentViewFailCount += 1;
      if (S.agentViewFailCount >= 3) markAgentViewUnavailable(error);
    } finally {
      if (S.agentPollRequest === ticket) {
        S.agentPollRequest = null;
        if (S.agentPollAgain) { S.agentPollAgain = false; return pollAgentView(); }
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
      Object.assign(S.agentRun, { messages: run.messages, live_start: run.live_start, queue: run.queue, waiting: run.waiting, _waitingSig: null });
      if (run.delivery_generation === S.agentRun.delivery_generation) {
        Object.assign(S.agentRun, { model: run.model, next_model: run.next_model, reasoning_effort: run.reasoning_effort });
      }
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
        // A tool tick can lead its durable message by a checkpoint.
        if (prior?.delivery_generation === row.delivery_generation && row.status === "running" &&
            prior?.last_call?.index > (row.last_call?.index ?? -1)) row.last_call = prior.last_call;
        row._workAt = prior && prior.work_live && row.work_live && Number.isFinite(prior._workAt) && Number.isFinite(Number(prior.work_ms)) && Number.isFinite(Number(row.work_ms))
          ? prior._workAt + (Number(row.work_ms) - Number(prior.work_ms)) : receivedAt;
        S.agentLifecycle.set(String(row.id), row);
      });
      traces.reconcileAgentTraces(S.agentsRows, true);
      traces.settleOrphanTraces(["spawn_subagent"], S.agentsRows);
      agentLiveUi.syncAgentReports();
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
