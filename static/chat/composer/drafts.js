// Per-thread drafts for text and attachments. Text syncs across the user's
// devices (PUT /chat/drafts, draft.updated events); attachments stay here.
import { S, draftKey, newSession } from '../state.js';

const SAVE_MS = 600;
// Stashed prompts share the draft rows; composer/slash.js owns them.
const STASH = "stash:";
// The new chat's draft, mirrored in this browser for chat-empty-boot.js,
// which shows it before first paint; the server's copy still decides.
const MIRROR = "fuse.chat.newDraft.v1";

// Code boxes (blocks.js) stand taller than their text, so the composer's
// height is kept with them, for the boot to reserve at this width. It is
// measured once the layout has settled (`measure`: a typing pause, leaving
// the page) while the box shows this text; otherwise the last one stays.
function mirrorDraft(text, measure = false) {
  try {
    if (!text) {
      localStorage.removeItem(MIRROR);
      return;
    }
    const entry = { uid: S.config.uid, text };
    const compose = measure && draftKey() === null && S.input.value === text ? S.input.closest("[data-chat-compose]") : null;
    if (compose) {
      if (compose.classList.contains("is-blocks")) {
        entry.box = { view: S.root.dataset.view, width: compose.clientWidth, height: compose.getBoundingClientRect().height };
      }
    } else {
      const last = JSON.parse(localStorage.getItem(MIRROR) || "null");
      if (last?.box && last.text === text && last.uid === entry.uid) entry.box = last.box;
    }
    localStorage.setItem(MIRROR, JSON.stringify(entry));
  } catch (_) {}
}

export function createDrafts(ctx) {
  const { input, net, sidebar, sync } = ctx;
    function persist(transcript = false) {
    try {
      if (S.modelId) localStorage.setItem(S.STORE_MODEL, S.modelId);
      localStorage.setItem(S.STORE_EFFORT, JSON.stringify(S.effortByModel));
    } catch (_) {}
    S.dirty = true;
    S.transcriptDirty ||= transcript;
    S.revision += 1;
    if (transcript) sync.enqueueSave(S.generation).catch(() => {});
    else sync.queueSave();
    sync.syncStatus();
  }

  // Server keys are strings: the plain new chat (null here) is "".
  const origin = S.draftOrigin = newSession();
  const pending = new Map();
  const timers = new Map();
  const sends = new Map();
  // Wire -> number of its save still on the way: until it lands, a snapshot
  // or event can predate it.
  const inflight = new Map();
  const saving = (wire) => pending.has(wire) || inflight.has(wire);
  // Wire -> when its last save came back (performance.now()): a snapshot
  // read begun before then can predate it.
  const landed = new Map();
  // Wire -> the text of this tab's last save until its own draft.updated
  // arrives: events come in order, so another device's before it is older.
  const unechoed = new Map();

  function flushDraft(wire, keepalive = false) {
    window.clearTimeout(timers.get(wire));
    timers.delete(wire);
    if (!pending.has(wire)) return;
    const text = pending.get(wire);
    pending.delete(wire);
    if (wire === "") mirrorDraft(text, true);
    const send = (sends.get(wire) || 0) + 1;
    sends.set(wire, send);
    inflight.set(wire, send);
    unechoed.set(wire, text.trim() ? text : "");
    net.api("/chat/drafts", { method: "PUT", keepalive, body: JSON.stringify({ key: wire, text, origin }) }).catch(() => {
      // Offline or refused: retry unless newer text is queued or was sent
      // since; resending this older text would overwrite it.
      if (pending.has(wire) || sends.get(wire) !== send) return;
      pending.set(wire, text);
      timers.set(wire, window.setTimeout(() => flushDraft(wire), 5000));
    }).finally(() => {
      landed.set(wire, performance.now());
      if (inflight.get(wire) === send) inflight.delete(wire);
    });
  }

  function saveStash(wire, text) {
    const body = String(text ?? "");
    const send = (sends.get(wire) || 0) + 1;
    sends.set(wire, send);
    inflight.set(wire, send);
    unechoed.set(wire, body.trim() ? body : "");
    return net.api("/chat/drafts", {
      method: "PUT",
      body: JSON.stringify({ key: wire, text: body, origin }),
    }).then((data) => {
      landed.set(wire, performance.now());
      return data;
    }, (error) => {
      if (sends.get(wire) === send) unechoed.delete(wire);
      throw error;
    }).finally(() => {
      if (inflight.get(wire) === send) inflight.delete(wire);
    });
  }

  if (S.stash) S.stash.save = saveStash;

  if (S.drafts) {
    S.drafts.save = (key, text) => {
      const wire = key ?? "";
      pending.set(wire, text);
      window.clearTimeout(timers.get(wire));
      timers.set(wire, window.setTimeout(() => flushDraft(wire), SAVE_MS));
    };
    // Leaving for another page must not drop the last keystrokes.
    window.addEventListener("pagehide", () => {
      [...pending.keys()].forEach((wire) => flushDraft(wire, true));
      if (draftKey() === null && S.syncInitialized) mirrorDraft(S.drafts.get(null) || "", true);
    });
    // A signed-out browser keeps no copy.
    window.addEventListener("submit", (event) => {
      if (event.target instanceof HTMLFormElement && event.target.getAttribute("action") === "/logout") mirrorDraft("");
    }, true);
    // The box may already show the new chat's draft as this browser kept it
    // (chat-empty-boot.js): the map holds it too, so sending or clearing it
    // before /chat/sync arrives also clears the server's.
    if (S.input?.value && draftKey() === null) S.drafts.remote(null, S.input.value);
  }

  function showDraft(key) {
    if (key !== draftKey() || S.input.value === (S.drafts.get(key) || "")) return;
    S.input.value = S.drafts.get(key) || "";
    input.resizeInput();
    input.syncComposer();
    input.syncEmptyComposer();
  }

  // A draft changed (`from`: the saving tab's origin). A local edit still
  // being saved, or saved after it, wins.
  function applyRemoteDraft(wire, text, from) {
    if (from === origin) {
      if (unechoed.get(wire) === (text || "")) unechoed.delete(wire);
      return;
    }
    if (saving(wire) || unechoed.has(wire)) return;
    if (wire.startsWith(STASH)) {
      if (text) S.stash.set(wire, text);
      else S.stash.delete(wire);
      input.syncComposer();
      return;
    }
    const key = wire === "" ? null : wire;
    S.drafts.remote(key, text || "");
    showDraft(key);
    if (wire === "") mirrorDraft(text || "");
    sidebar.renderHistory();
  }

  // Full snapshot (/chat/sync, read from `since`, performance.now()): the
  // server's set replaces every saved draft but those saved since.
  function acceptDrafts(map, since) {
    if (!map || typeof map !== "object") return;
    const stashKeys = new Set(S.stash.keys());
    Object.keys(map).forEach((wire) => { if (wire.startsWith(STASH)) stashKeys.add(wire); });
    stashKeys.forEach((wire) => {
      const text = String(map[wire] || "");
      if (unechoed.get(wire) === text) unechoed.delete(wire);
      if (saving(wire) || landed.get(wire) > since) return;
      unechoed.delete(wire);
      if (text) S.stash.set(wire, text);
      else S.stash.delete(wire);
    });
    input.syncComposer();
    // The new chat's is always among them: the box may show this browser's
    // copy (chat-empty-boot.js), which the server's replaces.
    const keys = new Set(["", ...[...S.drafts.keys()].map((key) => key ?? "")]);
    Object.keys(map).forEach((wire) => { if (!wire.startsWith(STASH)) keys.add(wire); });
    keys.forEach((wire) => {
      if (unechoed.get(wire) === String(map[wire] || "")) unechoed.delete(wire);
      if (saving(wire) || landed.get(wire) > since) return;
      unechoed.delete(wire);
      const key = wire === "" ? null : wire;
      S.drafts.remote(key, String(map[wire] || ""));
      showDraft(key);
      if (wire === "") mirrorDraft(String(map[wire] || ""));
    });
  }

  // A deleted chat's drafts went with it on the server: a save still queued
  // or retrying for it must not bring one back.
  function forgetDraft(key) {
    const wire = String(key ?? "");
    window.clearTimeout(timers.get(wire));
    timers.delete(wire);
    pending.delete(wire);
    unechoed.delete(wire);
    sends.set(wire, (sends.get(wire) || 0) + 1);
  }

  return {
    acceptDrafts,
    applyRemoteDraft,
    forgetDraft,
    persist,
    saveStash,
  };
}
