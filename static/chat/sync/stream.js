// Event stream: receiveEvent and the websocket connect loop.
import { S } from '../state.js';
import { pageActive } from '../core.js';
import { SERVER_OPTIONAL } from './apply.js';

// Terminal run/agent events and their sounds. Cancelled is silent: the Stop
// that caused it already played one. So is a soft stop, a completed turn that
// leaves subagents or background commands working (settled: false): the wake
// turn that delivers the last of them chimes. Failures always sound.
const RUN_SOUND = { "run.completed": "done", "run.failed": "error", "run.interrupted": "error" };
const OTHER_RUN_SOUND = { "run.completed": "doneSoft", "run.failed": "errorSoft", "run.interrupted": "errorSoft" };
const AGENT_SOUND = { "agent.failed": "agentFail", "agent.interrupted": "agentFail" };

// Only events that arrive live play: the backlog a (re)connect or gap replay
// sends before "ready" happened while nobody was listening.
function cue(name) {
  if (name && S.syncState === "live") window.fuseSound?.play(name, { event: true });
}

// The socket whose server resends a switched view's patches (its ready said
// view_replay), the thread whose resend is still to come, and whether one of
// its run.ticks was let go meanwhile.
let replaySocket = null;
let viewPending = "";
let tickWaived = false;

// The thread this tab shows, for the socket (app/chat_events.py): every other
// thread's run.progress comes as a run.tick. A socket starts with it in its
// address; this sends it again once the open thread changed.
export function sendThreadView() {
  const id = String(S.currentId || "");
  if (S._syncThreadSent === id || !S.socket || S.socket.readyState !== WebSocket.OPEN) return;
  // With the subagent view as last sent: an older server reads a view
  // without run_id as none.
  const view = { type: "view", run_id: S._syncViewSent || null, thread_id: id };
  // A reply streaming here went by as run.ticks while another thread was
  // open, and some may still be on their way: the server answers this view
  // with those patches whole, from the cursor the snapshot is durable to.
  const replay = Boolean(id) && S.socket === replaySocket && ["queued", "running"].includes(S.activeRun?.status) &&
    Number.isSafeInteger(S.viewCursor) && S.viewCursor > 0;
  if (replay) view.cursor = S.viewCursor;
  try {
    S.socket.send(JSON.stringify(view));
    S._syncThreadSent = id;
    viewPending = replay ? id : "";
    tickWaived = false;
  } catch (_) {}
}

// Whether this page is in front of its user, for the socket: while any page
// is, the server sends no Web Push (app/chat_events.py present).
function sendPresence() {
  const active = pageActive();
  if (S._syncActiveSent === active || !S.socket || S.socket.readyState !== WebSocket.OPEN) return;
  try {
    S.socket.send(JSON.stringify({ type: "view", active }));
    S._syncActiveSent = active;
  } catch (_) {}
}

// The archive list loads when the page first needs it: the archived view, a
// chat or project session that is not in the active list, a card that names
// one. Until then the Archived button shows the counts the sync carried
// (S.archivedCounts), read again when a row's place in the archive changes
// in a way this page cannot count.
let archive = null;

export function ensureArchive() {
  return archive ? archive.ensure() : Promise.resolve();
}

export function archiveMayHaveChanged() {
  archive?.stale();
}

export function createStream(ctx) {
  const { agents, apply, artifacts, avatar, composer, context, net, notices, panels, perms, persist, picker, secrets, sidebar, status, traces, transcript, turns, ui } = ctx;
  // Chats thread events named while the archive list was loading (loadArchive).
  let archiveTouched = null;
  // The newest archive load, and the debounced read of the counts.
  let archiveLoad = null;
  let countsTimer = 0;
  S.archiveLoaded = false;
  S.archivedCounts = null;
  // The compact event that last reopened the socket (receiveEvent).
  let tickReopened = 0;
  // The cursor a view answer rewound from while it replays (receiveView).
  let viewThrough = 0;
  // The newest connect: one a later connect superseded answers with it.
  let syncing = null;
  // When the open thread last had an agent event: its timer polls wait
  // while these keep coming (agents/view.js refreshAgents).
  S.agentEventAt = 0;
  window.addEventListener?.("focus", sendPresence);
  // Focus moving into an artifact frame blurs the window, not the page.
  window.addEventListener?.("blur", () => setTimeout(sendPresence, 0));
  globalThis.document?.addEventListener("visibilitychange", sendPresence);
    async function receiveEvent(event) {
    sendThreadView();
    if (event.id <= S.cursor) return;
    // A gap replay (replayGap) resends events this view already handled. Only
    // the open thread's run events can be new to it; the rest would fire their
    // side effects (notifications, refetches, unread badges) a second time.
    if (event.id <= S.replayedThrough && !(event.thread_id === S.currentId && event.type.startsWith("run."))) {
      S.cursor = event.id;
      return;
    }
    const payload = event.payload || {};
    if (payload.end_preview && event.thread_id === S.currentId && event.id > S.viewCursor) {
      // A compact end crossed the view change. Agent traces and an unsaved
      // edit need the original event before they can merge or save anything.
      if ((event.type === "agent.completed" || S.transcriptDirty) && tickReopened !== event.id) {
        // A replay is silent. Alert now if this tracked turn ended live.
        if (event.type.startsWith("run.") && S.activeRun?.id === payload.run_id) {
          cue(payload.settled !== false && RUN_SOUND[event.type]);
          status.notifyTurnDone(event.thread_id, payload, event.type);
        }
        tickReopened = event.id;
        connectSync(false, true);
        return;
      }
      // No payload.message: the terminal handler still alerts, but claims
      // neither cursor. Its reconcile (or the open's catch-up) must read.
      S.threadWatermark = 0;
    }
    if (event.type === "context.updated") {
      if (S.contextSaving) await S.contextSaving.catch(() => {});
      apply.acceptContext(payload);
    } else if (event.type === "projects.updated") {
      if (Array.isArray(payload.projects)) sidebar.acceptProjects(payload.projects);
      panels.syncProjectAgents();
    } else if (event.type === "notice.updated" || event.type === "notice.dismissed") {
      notices.receive(event.type, payload, event.thread_id);
    } else if (event.type === "permission.waiting") {
      const item = sidebar.threadById(event.thread_id);
      if (item && Boolean(item.waiting) !== Boolean(payload.waiting)) {
        item.waiting = Boolean(payload.waiting);
        sidebar.renderHistory();
      }
    } else if (event.type === "assistant.updated" && payload.profile) {
      avatar.accept(payload.profile);
      artifacts.refreshChoices();
    } else if (event.type === "favorites.updated") {
      picker.acceptFavorites(payload.models);
    } else if (event.type === "draft.updated") {
      composer.applyRemoteDraft(String(payload.key ?? ""), payload.text, payload.origin);
    } else if (event.type === "queue.updated") {
      if (event.thread_id === S.currentId) turns.syncQueue();
    } else if (event.type === "compaction.done" || event.type === "compaction.updated" || event.type === "compaction.pruned") {
      if (event.thread_id === S.currentId) {
        if (payload && payload.meter) context.acceptMeter(payload.meter);
        else if (payload && payload.compaction && payload.compaction.meter) context.acceptMeter(payload.compaction.meter);
        else context.syncContextMeter();
        apply.reconcileThread().catch(() => {});
      }
    } else if (event.type === "compaction.running") {
      if (S.compactingRequest?.id === event.thread_id) {
        S.compactingRequest = false;
        picker.releaseHint("compact");
      }
      if (event.thread_id === S.currentId) {
        S.compactionEventId = event.id;
        S.compacting = Boolean(payload.compacting);
        context.syncContextMeter();
        ui.syncLiveDock();
        if (!S.compacting) {
          if (payload.error) picker.setHint("Could not compact this chat: " + payload.error, true);
          else if (payload.reason === "cancelled") picker.setHint("Compaction cancelled.");
          else if (payload.reason === "not_enough") picker.setHint("Not enough history to compact yet.");
        }
      }
    } else if (event.type.startsWith("thread.")) {
      archiveTouched?.add(payload.id || event.thread_id);
      if (S.renameSaving) await S.renameSaving.catch(() => {});
      if (event.type === "thread.deleted") {
        if (S.historyQuery) sidebar.queueSearch();
        sidebar.threadGone(payload.id || event.thread_id);
        globalThis.fusePush?.clear(event.thread_id);
      } else {
        // Read on any device: its alert leaves this one too. The open thread's
        // own refetch also reads it, so keep an alert the user has not seen yet.
        if (payload.unread === false && globalThis.fusePush && (event.thread_id !== S.currentId || document.hasFocus())) {
          globalThis.fusePush.clear(event.thread_id);
        }
        const prior = sidebar.threadById(payload.id);
        // Refresh the search, but keep its current hits on screen until the new
        // ones land: clearing them first flipped content matches to the local
        // title filter on every thread event. Only what a hit row shows asks
        // again at once; a run writing messages moves content matches and
        // ages, and those wait for the slow refresh.
        if (S.historyQuery) {
          sidebar.queueSearch(Boolean(prior) && ["title", "archived", "pinned", "unread", "running"].every((key) => (payload[key] ?? prior[key]) === prior[key]));
        }
        if (prior && payload.title && payload.title !== prior.title) picker.releaseHint("title:" + payload.id);
        // Even from an event whose row a newer reply already replaced.
        S.serverRunning.set(payload.id, Boolean(payload.running));
        if (prior && payload.id !== S.currentId) prior.running = Boolean(payload.running);
        if (!prior || payload.revision >= prior.revision) sidebar.upsertLocal(payload);
        if (event.thread_id === S.currentId) panels.syncProjectAgents();
        if (event.thread_id === S.currentId && event.id > S.viewCursor) {
          await persist.flushSave().catch(() => {});
          if (event.thread_id === S.currentId && payload.revision > S.serverRevision) {
            if (payload.labels_only) {
              // A rename, pin, archive, permission mode or memory switch: all
              // of it is in this row; the transcript is as it was.
              apply.acceptLabels(payload);
              S.serverRevision = payload.revision;
            } else if (S.sendingThread === event.thread_id) {
              S.sendRaced = true;
            } else if (S.activeRun && !Array.isArray(payload.messages) && !payload.transcript_changed) {
              S.serverRevision = payload.revision;
            } else {
              await apply.reconcileThread();
            }
          }
        }
      }
      sidebar.renderHistory();
    } else if (event.type === "recap.updated") {
      if (event.thread_id === S.currentId) {
        const anchor = String(payload.anchor_id);
        if (!S.sending && !S.queuedTurns.length) S.dismissedRecapAnchors.get(S.currentId)?.delete(anchor);
        // The event is the whole recap, as a snapshot attaches it; only one
        // on a reply this view does not hold needs the thread.
        if (S.messages.some((msg) => msg.id === anchor)) {
          const recaps = S.threadRecaps.filter((row) => String(row.anchor_id) !== anchor).concat({ anchor_id: payload.anchor_id, text: payload.text, next: payload.next });
          S.threadRecaps = transcript.visibleRecaps({ id: S.currentId, recaps });
          transcript.paintRecaps();
        } else await apply.reconcileThread();
      }
    } else if (event.type === "recap.failed") {
      if (event.thread_id === S.currentId) picker.setHint("Could not generate a recap. Try /recap again.", true);
    } else if (event.type === "title.failed") {
      if (event.thread_id === S.currentId) picker.setHint("Title generation failed. Try /title again.", true);
    } else if (event.type.startsWith("run.") && event.thread_id && event.thread_id !== S.currentId &&
               (["run.started", "run.resumed", "run.completed", "run.cancelled", "run.failed", "run.interrupted"].includes(event.type))) {
      const item = sidebar.threadById(event.thread_id);
      if (item) {
        const started = event.type === "run.started" || event.type === "run.resumed";
        // A finished root turn can leave subagents working. Its thread.updated
        // follows in the same commit and carries the authoritative flag, so
        // only clear here when no thread row (and so no such event) exists.
        const next = started || (payload.revision != null ? item.running : false);
        if (started || payload.revision == null) S.serverRunning.set(item.id, next);
        // A finished conversation the user is not reading gets the sidebar
        // badge; opening the thread clears it (the snapshot GET marks read).
        if (!started && !item.unread) item.unread = true;
        if (item.running !== next || item.unread) {
          item.running = next;
          sidebar.renderHistory();
        }
      }
      status.notifyTurnDone(event.thread_id, payload, event.type);
      cue(payload.settled !== false && OTHER_RUN_SOUND[event.type]);
    } else if (event.thread_id === S.currentId && event.type === "agent.tick") {
      S.agentEventAt = Date.now();
      // Compact progress for subagents this socket is not viewing. Enough
      // for the agent tree and permission asks; the full patch stream of the
      // viewed agent arrives as regular agent.progress.
      if (Array.isArray(payload.permissions)) perms.syncPermQueueFromMessage({ permissions: payload.permissions });
      const row = S.agentsRows.find((item) => String(item.id) === String(payload.run_id));
      if (row) {
        if (Object.prototype.hasOwnProperty.call(payload, "current")) row.current = payload.current;
        if (payload.last_call) row.last_call = payload.last_call;
        row.quiet_s = 0;
        row.updated_at = new Date().toISOString();
        if (Date.now() - S._agentTickRenderAt > 1000) {
          S._agentTickRenderAt = Date.now();
          agents.renderAgentsList();
        }
      } else if (payload.run_id && Date.now() - S.agentsRefreshAt > 1500) {
        S.agentsRefreshAt = Date.now();
        agents.refreshAgents();
      }
    } else if (event.thread_id === S.currentId && event.type.startsWith("agent.")) {
      S.agentEventAt = Date.now();
      const cid = payload.child_id || payload.run_id;
      cue(AGENT_SOUND[event.type]);
      if (cid && event.type !== "agent.progress") {
        S.agentLifecycleEpoch += 1;
        const row = { ...payload, id: cid };
        if (!row.status && ["agent.started", "agent.resumed"].includes(event.type)) row.status = "queued";
        S.agentLifecycle.set(String(cid), row);
      }
      if (S.agentsOpen && cid === S.agentViewId && (!S.agentRun || S.agentRun.restarted)) S.agentPendingEvents.push(event);
      if (cid && event.type !== "agent.progress") traces.reconcileAgentTraces([payload], event.type === "agent.started" || event.type === "agent.resumed");
      if (event.type === "agent.progress") {
        if (payload.last_call) {
          const row = S.agentsRows.find(item => String(item.id) === String(cid));
          if (row) row.last_call = payload.last_call;
        }
        if (Array.isArray(payload.permissions)) perms.syncPermQueueFromMessage({ permissions: payload.permissions });
        if (payload.run_id === S.agentViewId) S.agentLastEventAt = Date.now();
        if (S.agentsOpen && S.agentViewId && payload.run_id === S.agentViewId && S.agentRun && !S.agentRun.restarted && event.id > (S.agentRun.event_cursor || 0)) {
          if (S.agentRun.status === "queued") S.agentRun.status = "running";
          S.agentRun.updated_at = new Date().toISOString();
          if (!S.agentRun.message || typeof S.agentRun.message !== "object") S.agentRun.message = {};
          apply.applyProgressPayload(S.agentRun.message, payload, true);
          S.agentRun.event_cursor = event.id;
          agents.scheduleAgentView();
          // Compaction rewrites the child's provider transcript. The live
          // bubble above is the post-handoff continuation; reload the seed so
          // the summary is shown and the replaced turns leave the panel.
          const compactedNow = (payload.events || []).some((obj) => {
            const fuse = obj && obj.fuse;
            return fuse && (fuse.event === "context" && fuse.phase === "compacted" || fuse.event === "notice" && agents.compactionMarkerText(fuse.message));
          });
          if (compactedNow) agents.pollAgentView();
        }
      }
      // Progress refreshes the open list as a poll does: not while these
      // events keep coming, unless its rows went stale.
      if (event.type === "agent.started" || !event.type.startsWith("agent.progress")) {
        agents.refreshAgents();
      } else if (S.agentsOpen && Date.now() - S.agentsRefreshAt > 1500) {
        S.agentsRefreshAt = Date.now();
        agents.refreshAgents({ poll: true });
      }
      if (S.agentsOpen && S.agentViewId && cid === S.agentViewId && event.type !== "agent.progress") {
        if (S.agentRun && event.id > (S.agentRun.event_cursor || 0)) {
          // Follow-ups and model picks do not change the cumulative message.
          // Its durable cursor can lag this notification; accept that refetch.
          if (event.type !== "agent.followup" && event.type !== "agent.model") S.agentRun.event_cursor = event.id;
          // A new leg starts an empty reply under the same id: its patches
          // wait for the snapshot that moves the old reply into the history.
          if (event.type === "agent.resumed" || event.type === "agent.started") S.agentRun.restarted = event.id;
          if (payload.status) S.agentRun.status = payload.status;
          else if (event.type === "agent.resumed" || event.type === "agent.started") S.agentRun.status = "queued";
          if (payload.cancel_requested != null) S.agentRun.cancel_requested = payload.cancel_requested;
          else if (event.type === "agent.resumed") S.agentRun.cancel_requested = false;
          if (payload.message) apply.applyProgressPayload(S.agentRun.message, payload, true);
          agents.scheduleAgentView();
        }
        agents.pollAgentView();
      }
    } else if (event.thread_id === S.currentId && event.id > S.viewCursor && event.type.startsWith("run.")) {
      S.lastRunReceiptAt = Date.now();
      if (event.type === "run.started" || !S.activeRun || S.activeRun.id !== payload.run_id) {
        // A turn sent from this view is in flight: its reply is the chat as of
        // its run.started, and what this socket carried meanwhile is replayed
        // from there once that reply lands (turns/send.js), so no read here.
        if (S.sendingThread === event.thread_id) S.sendRaced = true;
        else await apply.reconcileThread();
      } else if (event.type === "run.tick") {
        if (viewPending === event.thread_id) {
          // Sent before the server took this view: its answer resends it whole.
          tickWaived = true;
        } else if (tickReopened !== event.id) {
          // Compacted before the socket learned this thread is open: reopen it
          // here (once per event), and the patches come again whole.
          tickReopened = event.id;
          connectSync(false, true);
          return;
        } else await apply.reconcileThread();
      } else if (event.type === "run.progress") {
        // Applied while a message is being edited too: S.cursor moves past
        // this event either way, so a skipped patch would never come back.
        if (S.activeRun.status === "queued") S.activeRun.status = "running";
        const msg = S.messages.find((item) => item.id === payload.message_id);
        if (!msg) await apply.reconcileThread();
        else {
          apply.applyProgressPayload(msg, payload, false, S.syncState !== "live" || event.id <= S.replayedThrough);
          // Trace reconciliation walks every message x tool x lifecycle row;
          // run.progress arrives ~5x/s while streaming, so match the agent.tick
          // path's 1s cadence. Settled agent events still reconcile at once,
          // and thread snapshots rebuild traces from scratch.
          if (Date.now() - S.agentTraceRenderAt > 1000) {
            S.agentTraceRenderAt = Date.now();
            traces.reconcileAgentTraces([...S.agentLifecycle.values()]);
          }
          // Updates only exist once a steer split the reply (display_parts);
          // they resize frozen-prefix articles above the reading position, so
          // hold the viewport across the synchronous repaint.
          const updates = payload.updates || [];
          const updateViewport = updates.length ? transcript.captureThreadViewport() : null;
          let reconciled = false;
          for (const update of updates) {
            const index = S.messages.findIndex((item) => item.id === update.id);
            if (index < 0) { await apply.reconcileThread(); reconciled = true; break; }
            Object.assign(S.messages[index], update);
            const article = traces.articleFor(S.messages[index]);
            if (article) ui.updateAssistant(article, S.messages[index], false);
          }
          // A snapshot just applied set the cursors (newer than this event)
          // and restored its own viewport.
          if (!reconciled) {
            if (updateViewport) transcript.restoreThreadViewport(updateViewport);
            S.viewCursor = event.id;
            S.threadWatermark = event.id;
          }
          transcript.schedulePaintLast();
        }
      } else if (event.type === "run.cancel_requested") {
        if (S.activeRun && S.activeRun.id === payload.run_id) {
          S.stoppingRunId = payload.run_id || S.stoppingRunId;
          S.activeRun.cancel_requested = true;
          // A Stop from another tab or device shows here too.
          picker.holdHint("stop:" + payload.run_id, "Stopping…");
          status.setRunning();
        }
        S.viewCursor = event.id;
        S.threadWatermark = event.id;
      } else if (["run.completed", "run.cancelled", "run.failed", "run.interrupted"].includes(event.type)) {
        const msg = S.messages.find((item) => item.id === payload.message_id);
        if (msg && payload.message) {
          // The stored reply, as a snapshot applies it (apply.js acceptThread):
          // what it omits is gone, and the local stream state with it.
          for (const key of SERVER_OPTIONAL) if (!(key in payload.message)) delete msg[key];
          Object.assign(msg, payload.message);
          delete msg._raw;
          delete msg._reason;
        }
        // Applied, this view is current at the event and the reconcile below
        // is answered unchanged (a steered run's end keeps the thread's
        // watermark ahead, so that one reads the thread); a reply this view
        // lacks takes the full read.
        const applied = Boolean(msg && payload.message);
        if (msg && Array.isArray(msg.permissions)) {
          msg.permissions.forEach((perm) => {
            if (perm.kind === "tool_permission" && perm.status === "pending") perm.status = "cancelled";
          });
        }
        perms.sweepStuckPermCards();
        // Only the run the UI is tracking may clear live state; a late or
        // out-of-order terminal event for a previous run must not kill the
        // current turn's display.
        const isTracked = !S.activeRun || S.activeRun.id === payload.run_id;
        // A Stop from any tab or device pauses this device's queue for the thread.
        if (isTracked && event.type === "run.cancelled" && event.thread_id === S.currentId) turns.holdQueueForStop(payload.run_id, true);
        if (isTracked) {
          cue(payload.settled !== false && RUN_SOUND[event.type]);
          S.stoppingRunId = "";
          S.activeRun = null;
          status.setRunning();
          // A turn that ended or was stopped waits on nothing.
          secrets.close();
        }
        status.notifyTurnDone(event.thread_id, payload, event.type);
        if (payload.revision != null && !payload.end_preview) S.serverRevision = payload.revision;
        if (applied) {
          S.viewCursor = event.id;
          S.threadWatermark = event.id;
          if (isTracked) transcript.paintRecaps();
        }
        status.syncStatus();
        context.syncContextMeter();
        if (S.transcriptDirty && !S.streaming) await persist.flushSave().catch(() => {});
        await apply.reconcileThread();
        if (isTracked && S.historyStart != null && event.thread_id === S.currentId &&
            S.undoStack.at(-1)?.end === payload.message_id && S.messages.at(-1)?.id === payload.message_id) {
          S.historyRevision = S.serverRevision;
          sidebar.saveHistoryStacks();
        }
        if (isTracked) turns.drainQueue();
      }
    }
    S.cursor = Math.max(S.cursor, event.id);
  }

    // The server's answer to a view that named a cursor (sendThreadView): the
  // open thread's patches after it that went out as run.ticks, whole. They
  // are behind the socket's cursor, so they go through receiveEvent as a gap
  // replay's do. No events: the server could not resend them, and a waived
  // tick reopens the socket as it would have.
  async function receiveView(data, receive) {
    if (data.thread_id !== viewPending) return;
    viewPending = "";
    if (data.thread_id !== S.currentId) return;
    if (!Array.isArray(data.events)) {
      if (tickWaived) connectSync(false, true);
      return;
    }
    const through = S.cursor;
    const epoch = S.syncEpoch;
    S.replayedThrough = Math.max(S.replayedThrough, through);
    S.cursor = Math.min(S.cursor, S.viewCursor);
    viewThrough = through;
    try {
      await receive(data.events);
    } finally {
      viewThrough = 0;
      // A socket reopened meanwhile (replayGap) resends from its own cursor.
      if (epoch === S.syncEpoch) S.cursor = Math.max(S.cursor, through);
    }
  }

    // A live run's snapshot is durable only up to its stamped cursor, and the
    // run's later patches may already have gone by on this socket (another
    // thread was open, or the snapshot landed after them). Only the server can
    // resend them: reopen the socket at the snapshot's cursor. Once per cursor,
    // so a gap a replay cannot close falls back to a snapshot instead of looping.
    function replayGap() {
    const from = S.viewCursor;
    if (!Number.isSafeInteger(from) || from <= 0 || from >= Math.max(S.cursor, viewThrough) || from === S.gapReplayFrom) return false;
    S.gapReplayFrom = from;
    S.replayedThrough = Math.max(S.replayedThrough, S.cursor);
    S.cursor = from;
    connectSync(false, true);
    return true;
  }

    // The archive list loads beside the socket, so Send does not wait for it.
    // It is read after the sync answered, never older than data.cursor; a
    // chat a thread event named meanwhile keeps the row that event left.
    function loadArchive() {
    const touched = archiveTouched = new Set();
    const load = archiveLoad = net.api("/chat/threads?archived=1").then((data) => {
      // A newer load (a resync's) answers for this one.
      if (archiveTouched !== touched) return archiveLoad;
      archiveTouched = null;
      S.archivedThreads = S.archivedThreads.filter((item) => touched.has(item.id))
        .concat((data.archived || []).filter((item) => !touched.has(item.id)))
        .sort((a, b) => String(b.updated_at).localeCompare(String(a.updated_at)));
      S.archiveLoaded = true;
      sidebar.noteServerRunning(S.archivedThreads);
      panels.syncProjectAgents();
      // An archived chat opened first had no row for its title.
      sidebar.syncTitle();
      sidebar.renderHistory();
    });
    load.catch(() => {
      if (archiveLoad !== load) return;
      archiveLoad = null;
      if (archiveTouched === touched) archiveTouched = null;
    });
    return load;
  }

  archive = {
    // The load in flight answers; none in flight and none landed starts one.
    ensure: () => (S.archiveLoaded ? Promise.resolve() : archiveTouched ? archiveLoad : loadArchive()),
    stale() {
      if (S.archiveLoaded || !S.archivedCounts) return;
      window.clearTimeout(countsTimer);
      countsTimer = window.setTimeout(() => {
        net.api("/chat/threads?counts=1").then((data) => {
          if (S.archiveLoaded || !data.archived_counts) return;
          S.archivedCounts = data.archived_counts;
          sidebar.renderHistory();
        }).catch(() => {});
      }, 300);
    },
  };

    // onHistory runs once the thread list of a resync is in, before the
    // socket: the page's linked thread opens from there. A connect that a
    // later one replaces resolves with that one, so whoever waits on it
    // (boot.js) waits for the history it loads.
    function connectSync(resync = !S.syncInitialized, reopen = false, onHistory = null) {
    if (!resync && !reopen && net.isLive()) return Promise.resolve();
    return syncing = openSync(resync, reopen, onHistory);
  }

    async function openSync(resync, reopen, onHistory) {
    const epoch = ++S.syncEpoch;
    window.clearTimeout(S.reconnectTimer);
    window.clearTimeout(S.heartbeatTimer);
    if (S.socket) { S.socket.onclose = null; S.socket.close(); S.socket = null; }
    S.syncState = navigator.onLine ? "connecting" : "offline";
    S.syncLabel = navigator.onLine ? (S.reconnectAttempt ? "Reconnecting" : "Connecting") : "Disconnected";
    status.syncStatus();
    let needSnapshot = resync;
    const retry = () => {
      if (epoch !== S.syncEpoch) return;
      S.syncState = navigator.onLine ? "reconnecting" : "offline";
      S.syncLabel = navigator.onLine ? (S.reconnectAttempt ? "Disconnected" : "Reconnecting") : "Disconnected";
      status.syncStatus();
      // Once synced, a reconnect replays from S.cursor; a gap the server can
      // no longer replay answers resync_required.
      S.reconnectTimer = window.setTimeout(() => connectSync(needSnapshot), Math.min(30000, 700 * 2 ** Math.min(S.reconnectAttempt++, 6)) * (0.75 + Math.random() * 0.5));
    };
    try {
      if (resync) {
        const handled = S.cursor;
        const asked = performance.now();
        const data = await net.api("/chat/sync");
        if (epoch !== S.syncEpoch) return syncing;
        if (!Number.isSafeInteger(data?.cursor) || data.cursor < 0 || !Array.isArray(data.threads)) {
          throw new Error("Incomplete sync snapshot.");
        }
        S.cursor = data.cursor;
        S.syncInitialized = true;
        S.historyLoaded = true;
        const prior = sidebar.threadById(S.currentId);
        S.threads = data.threads.filter((item) => !item.archived);
        sidebar.noteServerRunning(data.threads);
        if (Array.isArray(data.projects)) sidebar.acceptProjects(data.projects, { silent: true });
        panels.syncProjectAgents();
        apply.acceptContext(data.context);
        composer.acceptDrafts(data.drafts, asked);
        picker.acceptFavorites(data.favorites);
        notices.accept(data.notices);
        // A server without counts sends no archive figures: load the list.
        S.archivedCounts = data.archived_counts || null;
        sidebar.resetSearchLists();
        if (S.historyQuery) sidebar.queueSearch();
        sidebar.syncThreadList(prior);
        if (onHistory) onHistory();
        // An archive list this page has (or is loading) is read again.
        if (S.archiveLoaded || archiveTouched || !S.archivedCounts) loadArchive().catch(() => {});
        await apply.reconcileThread();
        if (epoch !== S.syncEpoch) return syncing;
        // The socket must not start ahead of the thread snapshot's durable
        // cursor, or patches between the two would never be replayed.
        // Events this tab handled before the drop must not fire their side
        // effects again (see replayGap). Nor, on the first sync, those the
        // history just loaded already reflects.
        if (Number.isSafeInteger(S.viewCursor) && S.viewCursor > 0 && S.viewCursor < S.cursor) {
          S.replayedThrough = Math.max(S.replayedThrough, handled ? Math.min(handled, S.cursor) : S.cursor);
          S.cursor = S.viewCursor;
        }
      }
      needSnapshot = false;
      const url = new URL("/chat/events", location.href);
      url.protocol = location.protocol === "https:" ? "wss:" : "ws:";
      url.searchParams.set("cursor", String(S.cursor));
      S._syncThreadSent = String(S.currentId || "");
      url.searchParams.set("thread", S._syncThreadSent);
      url.searchParams.set("compact_ends", "1");
      // A new socket replays from S.cursor with this thread in its address.
      viewPending = "";
      const ws = S.socket = new WebSocket(url);
      ws.onopen = () => {
        heartbeat();
        // A compaction's end this page may never hear of (the server restarted
        // mid-summary): the snapshot says whether one is still running.
        if (S.compacting) apply.reconcileThread().catch(() => {});
        // Re-assert the viewed subagent so a reconnect keeps full patches
        // coming for it (the new socket starts with no view).
        S._syncViewSent = null;
        net.sendSyncView(S.agentsOpen ? S.agentViewId : "");
        sendThreadView();
        S._syncActiveSent = null;
        sendPresence();
      };
      const heartbeat = () => {
        window.clearTimeout(S.heartbeatTimer);
        S.heartbeatTimer = window.setTimeout(() => {
          if (epoch !== S.syncEpoch) return;
          net.markDisconnected();
          ws.close();
        }, S.HEARTBEAT_MS);
      };
      let chain = Promise.resolve();
      const receive = async (events) => {
        for (const event of events || []) {
          if (epoch !== S.syncEpoch) return;
          try {
            await receiveEvent(event);
          } catch (error) {
            if (error?.gap && event.thread_id === S.currentId && event.type?.startsWith("run.") && replayGap()) return;
            // A single poison event used to reject the whole sync chain,
            // closing the socket and stranding the run spinner until a
            // refresh. Heal instead: skip the event and refetch state.
            console.warn("Sync event handler failed", event && event.type, error);
            S.cursor = Math.max(S.cursor, Number(event && event.id) || S.cursor);
            if (event.type?.startsWith("agent.") && S.agentViewId) agents.pollAgentView().catch(() => {});
            else apply.reconcileThread().catch(() => {});
          }
        }
      };
      ws.onmessage = (message) => {
        if (epoch !== S.syncEpoch) return;
        heartbeat();
        chain = chain.then(async () => {
          if (epoch !== S.syncEpoch) return;
          const data = JSON.parse(message.data);
          if (data.type === "ping") { ws.send("pong"); return; }
          if (data.type === "resync_required") { connectSync(true); return; }
          if (data.type === "events") await receive(data.events);
          if (data.type === "view") await receiveView(data, receive);
          if (data.type === "ready") {
            replaySocket = data.view_replay ? ws : null;
            window.fuseBuild?.(data.build);
            S.cursor = Math.max(S.cursor, data.cursor);
            await apply.reconcileThread(true);
            if (epoch !== S.syncEpoch) return;
            if (S.reconnectAttempt) sidebar.refreshMeter();
            S.reconnectAttempt = 0;
            S.syncState = "live";
            S.syncLabel = "Live sync";
            status.syncStatus();
            await persist.flushPending().catch(() => {});
            if (epoch === S.syncEpoch && net.isLive()) turns.drainQueue();
          }
        }).catch((error) => { status.syncFailure(error); if (epoch === S.syncEpoch) ws.close(); });
      };
      ws.onclose = (event) => {
        S._syncViewSent = "";
        if (event.code === 4401) {
          S.syncState = "session";
          S.syncLabel = "Session expired. Sign in again.";
          status.syncStatus();
          net.signIn();
          return;
        }
        retry();
      };
      ws.onerror = () => ws.close();
    } catch (error) { status.syncFailure(error); retry(); }
  }

  return {
    connectSync,
    receiveEvent,
    replayGap,
  };
}
