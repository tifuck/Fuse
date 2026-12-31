// Turn persistence queue and thread URL.
import { S } from '../state.js';
import { newSession } from '../state.js';
import { snapshotJson } from '../sidebar/undo.js';

export function createPersist(ctx) {
  const { apply, net, overlays, panels, picker, sidebar, status, traces } = ctx;
  // Model, tools, context or effort changed here and not saved yet. Only
  // such a change queues a save from outside (composer/drafts.js persist);
  // a transcript edit saves at once.
  S.settingsDirty = false;
    // Clearing names the thread whose send settled. The open chat is only the
    // default, for callers that have not awaited since reading it.
    function setPendingTurn(value, id = S.currentId) {
    if (value) S.pendingTurns.set(String(value.id), value);
    else S.pendingTurns.delete(String(id));
    try {
      // The full undo snapshot makes an uncertain-ACK retry restorable after
      // a reload, but a multi-megabyte transcript must not evict the whole
      // sessionStorage store: past the cap the retry falls back to a fresh
      // snapshot of the untouched transcript.
      const rows = [...S.pendingTurns.values()].map(({ undoSnap, ...entry }) => {
        const snap = Array.isArray(undoSnap) && snapshotJson(undoSnap, 262144);
        const row = JSON.stringify(entry);
        // Reuse the exact JSON we measured rather than encoding the snapshot twice.
        return snap ? row.slice(0, -1) + ',"undoSnap":' + snap + '}' : row;
      });
      if (rows.length) sessionStorage.setItem(S.STORE_PENDING_TURN, "[" + rows.join(",") + "]");
      else sessionStorage.removeItem(S.STORE_PENDING_TURN);
    } catch (_) {}
  }

    function queueSave() {
    S.settingsDirty = true;
    saveSoon();
  }

    function saveSoon() {
    window.clearTimeout(S.saveTimer);
    const gen = S.generation;
    S.saveTimer = window.setTimeout(() => {
      enqueueSave(gen).catch(() => {});
    }, 200);
  }

    function enqueueSave(expectedGeneration) {
    window.clearTimeout(S.saveTimer);
    const task = S.saveChain.then(() => saveNow(expectedGeneration));
    S.saveChain = task.catch(() => {});
    return task;
  }

    async function flushSave() {
    window.clearTimeout(S.saveTimer);
    if (!S.dirty) return S.saveChain;
    return enqueueSave(S.generation);
  }

    async function flushPending() {
    window.clearTimeout(S.memoryTimer);
    if (S.memoryDirty) await panels.saveMemory();
    if (S.memoryToggleTask) {
      try { await S.memoryToggleTask; } catch (_) {}
    }
    if (S.memoryToggleError) {
      const err = S.memoryToggleError;
      S.memoryToggleError = null;
      throw Object.assign(new Error("Could not turn memory off for this chat; message not sent."), { local: true, cause: err });
    }
    await flushSave();
  }

    async function saveNow(expectedGeneration, retried = false) {
    if (expectedGeneration !== S.generation) return;
    if (!S.dirty) return;
    if (!S.currentId && !S.messages.length) {
      S.dirty = false;
      S.settingsDirty = false;
      S.pendingSave = null;
      return;
    }
    if (!net.isLive()) {
      net.markDisconnected();
      throw new Error("Could not connect to the backend");
    }
    const savedRevision = S.revision;
    const targetId = S.currentId;
    const payload = {
      model: S.modelId,
      context: S.threadContext,
      tools: panels.enabledTools(),
    };
    if (S.transcriptDirty && !traces.runIsActive(S.activeRun)) payload.messages = traces.serialMessages();
    if (targetId) {
      // A private catalog still loading is not a request to clear the
      // thread's saved model and effort when another setting changes.
      if (!S.modelId && S.config?.models_refreshing) delete payload.model;
      else payload.reasoning_effort = picker.currentEffort();
      payload.expected_revision = S.serverRevision;
      if (!S.pendingSave || S.pendingSave.id !== targetId || S.pendingSave.revision !== S.serverRevision) {
        S.pendingSave = { id: targetId, revision: S.serverRevision, command_id: newSession() };
      }
      payload.command_id = S.pendingSave.command_id;
    }
    try {
      if (!targetId) {
        S.pendingCreate ||= sidebar.bindCreatePayload({ ...payload, command_id: newSession() });
        const created = await net.api("/chat/threads", { method: "POST", body: JSON.stringify(S.pendingCreate) });
        if (expectedGeneration !== S.generation) return;
        S.currentId = created.id;
        S.pendingCreate = null;
        S.pendingProject = null;
        S.serverRevision = created.revision;
        S.sessionId = "thread-" + S.currentId;
        setThreadUrl(S.currentId);
        sidebar.upsertLocal(created);
        sidebar.renderHistory();
      } else {
        // Only the revision and the list row are read: the transcript is not
        // sent back (brief; packed, from a server that does not know brief).
        const updated = await net.api("/chat/threads/" + targetId + "?pack=1&brief=1", { method: "PATCH", body: JSON.stringify(payload) });
        if (expectedGeneration !== S.generation || S.currentId !== targetId) return;
        if (S.historyRevision === S.serverRevision) {
          S.historyRevision = updated.revision;
          if (S.undoStack?.length || S.redoStack?.length) sidebar.saveHistoryStacks?.();
        }
        S.serverRevision = updated.revision;
        S.pendingSave = null;
        sidebar.upsertLocal(updated);
        sidebar.renderHistory();
      }
      // A transcript edit withheld while a run is active is still unsaved.
      // It stays dirty (no requeue loop mid-run) and is flushed once the run
      // reaches a terminal event.
      const transcriptSent = Boolean(payload.messages) || !S.transcriptDirty;
      if (S.revision !== savedRevision) saveSoon();
      else {
        S.settingsDirty = false;
        if (transcriptSent) { S.dirty = false; S.transcriptDirty = false; }
      }
      // Only a save error is this save's to clear; other toasts keep their time.
      if (!S.dirty) picker.releaseHint("save");
      status.syncStatus();
    } catch (error) {
      if (expectedGeneration !== S.generation) throw error;
      if (!targetId && error.status && error.status < 500) S.pendingCreate = null;
      if (error.status === 404) {
        S.dirty = false;
        S.settingsDirty = false;
        S.transcriptDirty = false;
        S.pendingSave = null;
        sidebar.threadGone(targetId);
        return;
      }
      if (error.status === 409) {
        S.pendingSave = null;
        // A transcript conflict yields to the server. A settings-only save
        // stays dirty so the snapshot keeps the user's choice and re-saves it.
        if (payload.messages) {
          S.dirty = false;
          S.settingsDirty = false;
          picker.setHint("This chat changed elsewhere; your edit was not saved.", true);
        }
        S.transcriptDirty = false;
        await apply.reconcileThread();
        if (!payload.messages && !retried && S.dirty && S.settingsDirty && expectedGeneration === S.generation) {
          window.clearTimeout(S.saveTimer);
          return saveNow(expectedGeneration, true);
        }
        return;
      }
      S.dirty = true;
      if (net.isTransportError(error)) net.markDisconnected();
      else status.showFailure("Could not save the chat", error, "save");
      throw error;
    }
  }

    function setThreadUrl(id, { stay = false } = {}) {
    ctx.onThreadChange?.(id);
    const url = new URL(window.location.href);
    if (id) url.searchParams.set("t", String(id));
    else url.searchParams.delete("t");
    // Closing a layer (e.g. the drawer a chat was picked from) steps history
    // back asynchronously; write the address once that entry is current.
    if (!stay) overlays.dropDrawerLayers();
    FuseBack.whenSettled(() => {
      if (stay) {
        // Still on the mobile list (the open chat was deleted or archived):
        // update the address only, keep whatever entry we are on.
        window.history.replaceState(window.history.state, "", url);
        return;
      }
      const mark = S.historyMobile.matches ? { fuseChat: true } : {};
      if (mark.fuseChat && !(history.state && history.state.fuseChat)) {
        // Mobile: entering a chat leaves the previous entry (the chat list) below,
        // so a back swipe returns to the list instead of leaving the app.
        window.history.pushState(mark, "", url);
      } else {
        window.history.replaceState(mark, "", url);
      }
    });
  }

  return {
    enqueueSave,
    flushPending,
    flushSave,
    queueSave,
    saveSoon,
    setPendingTurn,
    setThreadUrl,
  };
}
