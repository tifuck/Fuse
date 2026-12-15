// Run and sync status painting, failure banner, cancel results.
import { S } from '../state.js';
import { pageActive, runIsStopping } from '../core.js';

let renderedRunState = "";

export function createStatus(ctx) {
  const { agents, apply, composer, net, notices, picker, sidebar, traces, transcript, turns, ui } = ctx;
    // What failed is the title, why is the message. A provider limit reads as
  // a warning, as it does in the transcript. With `key` the error stays
  // until the action that failed clears it by succeeding (or it is closed).
    function showFailure(action, error, key) {
    const message = (error && error.message) || "Request failed.";
    const tone = ui?.parseProviderError?.(message).tone === "limit" ? "warn" : true;
    if (key) picker.holdHint(key, message, tone, 0, action);
    else picker.setHint(message, tone, undefined, action);
  }

    function syncStatus() {
    const el = S.root.querySelector("[data-sync-label]");
    const bar = S.root.querySelector("[data-sync-state]");
    const live = net.isLive();
    let text = S.syncLabel;
    let state = live ? "live" : S.syncState;
    let fault = false;
    if (S.syncState === "session") {
      text = "Session expired. Sign in again.";
      fault = true;
    } else if (!live) {
      if (S.syncState === "offline" || (S.syncState === "reconnecting" && S.reconnectAttempt > 0)) {
        text = "Disconnected";
        state = "disconnected";
      }
    } else if (S.pendingTurn?.id === S.currentId) {
      text = "Send unconfirmed. Retry safely.";
    }
    if (el) el.textContent = text;
    if (bar) {
      bar.dataset.syncState = state;
      bar.classList.toggle("is-fault", fault);
      const hideSync = !fault && !S.pendingTurns.size && S.pendingTurn?.id !== S.currentId && state !== "disconnected" && state !== "session";
      bar.hidden = hideSync;
    }
    const retry = S.root.querySelector("[data-sync-retry]");
    if (retry) retry.hidden = !(live && S.pendingTurn?.id === S.currentId);
    const discard = S.root.querySelector('[data-pending-discard]');
    if (discard) discard.hidden = !S.pendingTurns.size;
    composer.syncComposer();
    notices.render();
  }

    function syncFailure(error) {
    if (error?.status === 404 && S.currentId) {
      sidebar.threadGone(S.currentId);
      return;
    }
    // A refused read (5xx, 429) too: only the reconnect path (stream.js
    // connectSync, with its backoff) reads the thread again and goes live.
    net.markDisconnected();
  }

    function setRunning(repaint = true) {
    const prior = S.streaming;
    S.streaming = Boolean(S.activeRun && ["queued", "running"].includes(S.activeRun.status) && !runIsStopping(S.activeRun));
    document.body.classList.toggle("is-streaming", S.streaming);
    if (transcript.clockNeeded()) transcript.startLiveClock();
    else transcript.stopLiveClock();
    const current = sidebar.threadById(S.currentId);
    if (current) current.running = sidebar.currentThreadBusy();
    const state = `${S.activeRun?.id || ""}:${S.activeRun?.message_id || ""}:${S.activeRun?.status || ""}:${runIsStopping(S.activeRun)}`;
    if (prior !== S.streaming || state !== renderedRunState) {
      renderedRunState = state;
      sidebar.renderHistory();
      if (repaint && S.messages.length) transcript.schedulePaintLast();
    }
    sidebar.syncRunSpinners();
    // The agent tree's main row says whether the main agent is working.
    if (prior !== S.streaming) agents.renderAgentsList();
    composer.syncComposer();
    ui.syncLiveDock();
    turns.renderQueue();
    // "Stopping…" leaves the moment its run is no longer active or stopping.
    for (const held of picker.heldHints()) {
      if (held.startsWith("stop:") && !(traces.runIsActive(S.activeRun) && runIsStopping(S.activeRun) && S.activeRun.id === held.slice(5))) picker.releaseHint(held);
    }
  }

    // One alert per finished turn, never two. While this page is in front of
    // its user: the in-app card (none for the open chat), and the server sends
    // no Web Push (app/chat_events.py present). Otherwise the OS alert: Web
    // Push from the server, or a local one where this device has no push
    // service. A turn that ended while the socket was down (a sleeping laptop)
    // gets the card, not a burst of OS alerts on wake.
    function notifyTurnDone(threadId, payload, type) {
    if (type !== "run.completed" && type !== "run.failed") return;
    // Subagents or background commands still owe a report: the wake turn
    // that delivers the last of them is the one that alerts.
    if (payload && payload.settled === false) return;
    // A background turn's preview is only a message for these two alerts.
    if (payload?.end_preview) payload = { ...payload, message: payload.end_preview };
    const active = pageActive();
    const alerts = window.fusePush;
    if (!active && alerts?.push) return;
    if (active || !alerts?.local || S.syncState !== "live") {
      notices.turnDone(threadId, payload, type);
      return;
    }
    try {
      const thread = sidebar.threadById(threadId);
      const title = thread && thread.title ? `Fuse · ${thread.title}` : "Fuse";
      let body = "";
      const msg = payload && payload.message;
      if (msg) {
        // The final text block, not the whole turn's joined content.
        const last = (msg.segments || []).filter((part) => part.type === "content" && String(part.text || "").trim()).pop();
        body = String(msg.error || (last && last.text) || msg.content || "").trim().slice(0, 160);
      }
      window.fusePush.show(threadId, title, body || "Reply finished.", () =>
        sidebar.openThread(threadId).catch((error) => showFailure("Could not open the chat", error)));
    } catch {}
  }

    function healStuckRun(run) {
    if (!traces.runIsActive(run) || !run.id) return;
    // The server checkpoints a live run constantly, so updated_at is the
    // liveness signal; creation age says nothing because agent turns may
    // legitimately run for hours. Only heal a run whose checkpoints have
    // gone stale. 30 min is well past the server 180s stall reaper, so this
    // only fires on a truly dead row; one asked to stop is force-finished by
    // the server within seconds (chat_runs FORCE_CANCEL_SECONDS), so 2 min.
    const staleMs = (row) => (row.cancel_requested ? 2 : 30) * 60 * 1000;
    const stamp = Date.parse(run.updated_at || run.created_at || "");
    const idleMs = Number.isFinite(stamp) ? Date.now() - stamp : Infinity;
    if (idleMs < staleMs(run)) return;
    if (S.healRunId === run.id) return;
    S.healRunId = run.id;
    const runId = run.id;
    net.api("/chat/runs/" + encodeURIComponent(runId))
      .then((fresh) => {
        const fr = fresh || {};
        if (!["queued", "running"].includes(fr.status)) return null;
        const freshStamp = Date.parse(fr.updated_at || fr.created_at || "");
        const freshIdle = Number.isFinite(freshStamp) ? Date.now() - freshStamp : Infinity;
        if (freshIdle < staleMs(fr)) return null;
        // No user Stop: nothing queued is held (held_before 0 holds none).
        return net.api("/chat/runs/" + encodeURIComponent(runId) + "/cancel", { method: "POST", body: JSON.stringify({ held_before: 0 }) });
      })
      .then((data) => { if (data) applyCancelResult(data, runId); })
      .then(() => apply.reconcileThread().catch(() => {}))
      .catch(() => {})
      .finally(() => { if (S.healRunId === runId) S.healRunId = ""; });
  }

    function applyCancelResult(data, runId) {
    const run = data && data.run;
    // A late acknowledgement must not install a stopped thread's run into an
    // idle thread (or resurrect a run already cleared by a terminal event).
    if (runId && S.activeRun?.id !== runId) return;
    if (!run) {
      if (S.activeRun && (!runId || S.activeRun.id === runId)) {
        if (!runId || S.stoppingRunId === runId) S.stoppingRunId = "";
        S.activeRun = null;
        setRunning();
      }
      return;
    }
    if (traces.runIsActive(run)) {
      S.stoppingRunId = run.id || runId || S.stoppingRunId;
      S.activeRun = { ...(S.activeRun || {}), ...run, cancel_requested: true };
      setRunning();
      return;
    }
    if (S.activeRun && S.activeRun.id === (run.id || runId)) {
      if (!runId || S.stoppingRunId === (run.id || runId)) S.stoppingRunId = "";
      S.activeRun = null;
      setRunning();
    }
  }

  return {
    applyCancelResult,
    healStuckRun,
    notifyTurnDone,
    setRunning,
    showFailure,
    syncFailure,
    syncStatus,
  };
}
