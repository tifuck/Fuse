// Queued turns: store, render, drain, dispatch.
import { S, draftKey } from '../state.js';
import { newSession } from '../state.js';
import { readQueue, writeQueueItem, deleteQueueItem, pendingQueueDeletes, queueItemDeleted, queueOrder } from './queue-store.js';

// No automatic replay once the command ledger may have forgotten a send
// (app/chat_tx.py COMMAND_RECEIPT_DAYS). Keep the text for explicit Send now.
const RETRY_MS = 30 * 24 * 60 * 60 * 1000;

let queueDraining = false;
// Ids of queued items being sent now. Kept apart from the item objects: a
// storage reload (another tab) or a Stop hold replaces those mid-send.
const inFlight = new Set();
// Held queue item ids per thread, when storage is unavailable.
const heldMemory = new Map();
// The server keeps a copy of every item (app/chat_queue.py) and starts it
// when the running turn ends, so a hidden, asleep or closed tab cannot stall
// the queue. Writes in flight (by item id), and Cancels not confirmed yet.
export function createQueue(ctx) {
  const { composer, net, panels, picker, send, sync, traces, transcript, ui } = ctx;
  const mirroring = new Map();
  const unsyncedDeletes = new Map();
  const deleting = new Map();
  const deleteRetries = new Map();
  let drainHeld = null;
  // Messages queued on the user's other devices, for the open chat. Kept in
  // memory: the server owns them, starts them and lists them again (syncQueue).
  let remote = { thread: null, items: [] };
  // Queue changes of this tab on their way to the server. A list read while
  // one runs, or begun before it ended, can predate it and is read again.
  let working = 0;
  let changes = 0;
  let stale = false;
  let reading = false;
  let drainWaiting = false;
  // Messages being withdrawn from a subagent.
  const recalling = new Set();

  function pendingDeletes(origin) {
    return [...unsyncedDeletes.values()].filter(([thread]) => thread === origin);
  }

  function beginChange() {
    let open = true;
    working += 1;
    changes += 1;
    return () => {
      if (!open) return;
      open = false;
      working -= 1;
      changes += 1;
      if (!working && stale) syncQueue();
    };
  }

  // This browser's messages and the other devices', in send order.
  function threadQueue(id = S.currentId) {
    const own = readQueue(id).filter((item) => typeof item.text === "string");
    if (remote.thread !== id) return own;
    const ids = new Set(own.map((item) => item.id));
    return own.concat(remote.items.filter((item) => !ids.has(item.id) && !queueItemDeleted(id, item.id))).sort(queueOrder);
  }

  function dropItem(origin, id, pending = false) {
    if (remote.thread === origin) remote.items = remote.items.filter((item) => item.id !== id);
    deleteQueueItem(origin, id, pending);
  }

  // The server has this item: from here on its list says whether it still waits.
  function markMirrored(origin, id) {
    if (origin === S.currentId) for (const item of S.queuedTurns) if (item.id === id) item.mirrored = true;
    try {
      const item = readQueue(origin).find((entry) => entry.id === id);
      if (item && !item.mirrored) writeQueueItem(origin, { ...item, mirrored: true });
    } catch (_) {}
  }

  // Shows what the server has queued: messages from other devices, and which
  // of this browser's another device held, resumed, edited or removed.
  async function syncQueue() {
    if (!S.currentId) return;
    stale = true;
    if (reading || working) return;
    reading = true;
    try {
      while (stale && !working && S.currentId) {
        stale = false;
        const origin = S.currentId;
        const began = changes;
        const known = new Map(S.queuedTurns.map((item) => [item.id, item]));
        const data = await net.api("/chat/threads/" + encodeURIComponent(origin) + "/queue?have=" + encodeURIComponent([...known.keys()].join(",")));
        if (origin !== S.currentId || began !== changes) stale = true;
        else if (Array.isArray(data.items)) acceptQueue(origin, data.items.map((item) => ({ ...known.get(item.id), ...item })));
      }
    } catch (_) {
      // Offline: the chat is read again on reconnect, and its queue with it.
    } finally { reading = false; }
    if (stale || !drainWaiting) return;
    drainWaiting = false;
    drainQueue();
  }

  function acceptQueue(origin, items) {
    const listed = new Map(items.map((item) => [item.id, item]));
    let own = [];
    try {
      own = readQueue(origin);
      // Sent, edited or removed on another device.
      for (const item of own) if (item.mirrored && !listed.has(item.id) && !inFlight.has(item.id)) deleteQueueItem(origin, item.id);
    } catch (_) {}
    const ids = new Set(own.map((item) => item.id));
    remote = { thread: origin, items: items.filter((item) => !ids.has(item.id)).map((item) => ({ ...item, mirrored: true, remote: true })) };
    const held = heldIds(origin);
    for (const id of [...held]) if (listed.has(id) ? !listed.get(id).held : !ids.has(id)) {
      held.delete(id);
      try { localStorage.removeItem(queueHoldKey(origin) + '.' + id); } catch (_) {}
    }
    for (const item of items) if (item.held) {
      held.add(item.id);
      try { localStorage.setItem(queueHoldKey(origin) + '.' + item.id, '1'); } catch (_) {}
    }
    heldMemory.set(String(origin), [...held]);
    try { S.queuedTurns = threadQueue(origin); } catch (_) {}
    renderQueue();
  }

  function restoreDeletes() {
    try {
      for (const [thread, id] of pendingQueueDeletes()) {
        if (!unsyncedDeletes.has(thread + "\n" + id)) unmirror(thread, id);
      }
    } catch (_) {}
  }

  restoreDeletes();

    // This tab's current settings, which the server sends a queued item with.
    function queueSettings() {
    return { model: S.modelId, tools: panels.enabledTools(), context: S.threadContext, reasoning_effort: picker.currentEffort() };
  }

    // The body the server stores and later sends.
    function queueBody(item, extra) {
    return { id: item.id, text: item.text, attachments: item.attachments || [], ...queueSettings(),
      priority: item.priority || 0, created: item.created || 0, ...extra };
  }

    // `after`: a write to land first, so a batch reaches the server in queue
    // order (on an idle chat the server starts whichever item it has first).
    function mirror(origin, item, extra, after = null) {
    const body = JSON.stringify(queueBody(item, extra));
    // Mirroring on an idle chat can itself start a turn. As with a drain,
    // wait for this chat's Cancels and unconfirmed sends to settle first.
    const post = () => {
      const pending = origin === S.currentId ? S.pendingTurn : S.pendingTurns.get(String(origin));
      if (pending || pendingDeletes(origin).length) return {};
      return net.api("/chat/threads/" + encodeURIComponent(origin) + "/queue", { method: "POST", body });
    };
    const done = beginChange();
    const write = Promise.resolve(after).then(post)
      .then((data) => {
        if (data.held) holdQueued(item.id, origin);
        if (!data.sent) {
          if (data.ok) markMirrored(origin, item.id);
          return data;
        }
        acknowledgeQueuedTurn(origin, item.id);
        if (origin === S.currentId) sync.reconcileThread().catch(() => {});
        return data;
      });
    mirroring.set(item.id, write);
    write.catch((error) => {
      // Settled on another device, or refused for good: the server's list says which.
      if (error.status !== 409) return;
      markMirrored(origin, item.id);
      stale = true;
    }).finally(() => {
      if (mirroring.get(item.id) === write) mirroring.delete(item.id);
      done();
    });
    return write;
  }

    // Stop holds what the server has queued: it must have every item first.
    function mirrorsSettled() {
    return Promise.allSettled([...mirroring.values()]);
  }

    // Until the server confirms a Cancel it may still send the item, so a
    // failed one is retried: only success, 404 (the chat is gone) or 409
    // settles it, never a 5xx, 429 or lost connection.
    function unmirror(origin, id, attempt = 0) {
    const key = origin + "\n" + id;
    if (deleting.has(key)) return deleting.get(key);
    unsyncedDeletes.set(key, [origin, id]);
    window.clearTimeout(deleteRetries.get(key));
    deleteRetries.delete(key);
    const settled = beginChange();
    const done = () => {
      unsyncedDeletes.delete(key);
      try { deleteQueueItem(origin, id); } catch (_) {}
      if (origin !== S.currentId || pendingDeletes(origin).length) return;
      picker.releaseHint("queue-delete");
      if (!queueDraining) loadQueue();
      if (drainHeld) {
        const opts = drainHeld;
        drainHeld = null;
        drainQueue(opts);
      }
    };
    // Send after our in-flight copy. The server ledger covers other tabs
    // and a lost reply whose copy lands later.
    const request = Promise.resolve(mirroring.get(id)).catch(() => {})
      .then(() => net.api("/chat/threads/" + encodeURIComponent(origin) + "/queue/" + encodeURIComponent(id), { method: "DELETE" }))
      .then(done, (error) => {
        if (error.status === 409 && origin === S.currentId) picker.setHint("This message was already sent.", true);
        if (error.status === 404 || error.status === 409) return done();
        if (unsyncedDeletes.has(key)) deleteRetries.set(key, window.setTimeout(() => unmirror(origin, id, attempt + 1), Math.min(30000, 1000 * 2 ** attempt)));
      }).finally(() => { deleting.delete(key); settled(); });
    deleting.set(key, request);
    return request;
  }

    // The server refused to start a held item: show it as held, with Send now.
    function holdQueued(id, threadId = S.currentId) {
    if (!threadId) return;
    const ids = heldIds(threadId);
    ids.add(id);
    heldMemory.set(String(threadId), [...ids]);
    try { localStorage.setItem(queueHoldKey(threadId) + '.' + id, '1'); } catch (_) {}
    if (threadId === S.currentId) renderQueue();
  }

    function parseSlashCommand(text) {
    const match = String(text || "").trim().match(/^\/([a-z][a-z-]*)(?:\s+([\s\S]*))?$/i);
    if (!match) return null;
    if (!S.SLASH_COMMANDS.some(command => command.name === match[1].toLowerCase())) return null;
    return { name: match[1].toLowerCase(), arg: (match[2] || "").trim() };
  }

    // `count`: how many the server has queued, from the snapshot just read.
    function retireAcceptedQueue(count = 0) {
    const pending = S.queuedTurns.filter((item) => !S.acceptedQueueCommands.has(item.id) && !S.acceptedQueueCommands.has(item.id + ":turn"));
    if (pending.length !== S.queuedTurns.length) {
      for (const item of S.queuedTurns) if (!pending.includes(item)) {
        try { dropItem(S.currentId, item.id); } catch (_) {}
      }
      S.queuedTurns = pending;
      renderQueue();
    }
    if (count || S.queuedTurns.length) syncQueue();
  }

    function queueStoreKey(id = S.currentId) {
    return "fuse.chat.queue." + id;
  }

    // Stop means stop: messages queued when the user stopped a reply wait
    // for an explicit Send now instead of draining into a new turn. Messages
    // queued after the Stop are new instructions and send as usual. Held ids
    // are per thread and outlive reloads; storage is shared by this
    // browser's tabs.
    function queueHoldKey(id = S.currentId) {
    return "fuse.chat.queue.held." + id;
  }

    function heldIds(id = S.currentId) {
    if (!id) return new Set();
    try {
      const raw = JSON.parse(localStorage.getItem(queueHoldKey(id)) || "[]");
      const ids = new Set(Array.isArray(raw) ? raw.map(String) : []);
      for (const key of ids) localStorage.setItem(queueHoldKey(id) + '.' + key, '1');
      localStorage.removeItem(queueHoldKey(id));
      for (let i = 0; i < localStorage.length; i++) {
        const key = localStorage.key(i);
        if (key?.startsWith(queueHoldKey(id) + '.')) ids.add(key.slice(queueHoldKey(id).length + 1));
      }
      return ids;
    } catch (_) {
      return new Set(heldMemory.get(String(id)) || []);
    }
  }

    // Kept for later on a voice call (app/chat_queue.py SAVED_PREFIX).
    function isSaved(id) {
    return String(id).startsWith("voice-call-saved-");
  }

    function queueHeld(id = S.currentId) {
    return heldIds(id).size > 0;
  }

    // A user Stop of the tracked run holds what is queued now. Send now's own
    // stop is not a hold, and this tab's Stop already held at click time (its
    // cancel event must not also hold messages typed while stopping).
    // The stop-cause marker is how tabs share why a run ended: 'stop' means a
    // user Stop whose queued messages must hold, 'send-now' means Send now
    // interrupted the run and must not hold. It is timestamped so stale
    // markers can be swept without touching a run another tab just stopped.
    const CAUSE_TTL = 60 * 60 * 1000;

    function causeOf(runId) {
    if (!runId) return "";
    try {
      const raw = localStorage.getItem('fuse.chat.queue.cancel.' + runId) || "";
      const [kind, at] = raw.split(':');
      if (kind === 'stop' || kind === 'send-now') {
        if (!at || Date.now() - Number(at) < CAUSE_TTL) return kind;
        localStorage.removeItem('fuse.chat.queue.cancel.' + runId);
      }
    } catch (_) {}
    return "";
  }

    function markCause(runId, kind) {
    try { localStorage.setItem('fuse.chat.queue.cancel.' + runId, kind + ':' + Date.now()); } catch (_) {}
  }

    function sweepCauses() {
    try {
      for (let i = localStorage.length - 1; i >= 0; i -= 1) {
        const key = localStorage.key(i);
        if (key?.startsWith('fuse.chat.queue.cancel.')) causeOf(key.slice('fuse.chat.queue.cancel.'.length));
      }
    } catch (_) {}
  }

    function holdQueueForStop(runId, fromEvent = false) {
    const cause = causeOf(runId);
    if (runId && (S.sendNowRuns.has(runId) || cause === 'send-now')) return;
    if (fromEvent && runId && (S.locallyStoppedRuns.has(runId) || cause === 'stop')) return;
    const hold = { thread: S.currentId, runId, stopped: Boolean(runId) && !S.locallyStoppedRuns.has(runId), marked: Boolean(runId) && !cause, ids: [] };
    if (runId) {
      S.locallyStoppedRuns.add(runId);
      markCause(runId, 'stop');
    }
    try { S.queuedTurns = threadQueue(); } catch (_) {}
    changes += 1;
    const ids = heldIds();
    for (const item of S.queuedTurns) if (!inFlight.has(item.id) && !ids.has(item.id)) { ids.add(item.id); hold.ids.push(item.id); }
    heldMemory.set(String(S.currentId), [...ids]);
    try { for (const id of ids) localStorage.setItem(queueHoldKey() + '.' + id, '1'); } catch (_) {}
    renderQueue();
    return hold;
  }

    // A Stop whose cancel failed stopped nothing: undo exactly what its hold added.
    function releaseStopHold(hold) {
    if (!hold) return;
    if (hold.stopped) S.locallyStoppedRuns.delete(hold.runId);
    if (hold.marked) try { localStorage.removeItem('fuse.chat.queue.cancel.' + hold.runId); } catch (_) {}
    const ids = heldIds(hold.thread);
    for (const id of hold.ids) ids.delete(id);
    heldMemory.set(String(hold.thread), [...ids]);
    try { for (const id of hold.ids) localStorage.removeItem(queueHoldKey(hold.thread) + '.' + id); } catch (_) {}
    if (hold.thread === S.currentId) renderQueue();
  }

    function persistQueue(item) {
    if (!S.currentId || !item) return false;
    try { writeQueueItem(S.currentId, item); return true; } catch (_) { return false; }
  }

    function heldForSend() {
    const ids = heldIds();
    const cutoff = Date.now() - RETRY_MS;
    for (const item of S.queuedTurns) {
      if (item.remote || ids.has(item.id) || inFlight.has(item.id) || item.created > cutoff || item.releasedAt > cutoff) continue;
      holdQueued(item.id);
      ids.add(item.id);
    }
    return ids;
  }

    function loadQueue(count = 0) {
    restoreDeletes();
    S.queuedTurns = [];
    if (!S.currentId) return renderQueue();
    try {
      S.queuedTurns = threadQueue();
      sweepCauses();
    } catch (_) {}
    retireAcceptedQueue(count);
    // Items queued offline, or before the server kept a copy. A held one
    // stays local until Send now carries it with its release.
    const held = heldForSend();
    let after = null;
    for (const item of S.queuedTurns) {
      if (mirroring.has(item.id)) after = mirroring.get(item.id).catch(() => {});
      else if (!item.mirrored && !held.has(item.id) && !inFlight.has(item.id)) after = mirror(S.currentId, item, undefined, after).catch(() => {});
    }
    renderQueue();
  }

    function acknowledgeQueuedTurn(origin, id) {
    if (origin === S.currentId) {
      S.queuedTurns = S.queuedTurns.filter((entry) => entry.id !== id);
      renderQueue();
    }
    try { dropItem(origin, id); } catch (_) {}
  }

    // What the composer shows as queued: for the agent on screen.
    function viewedAgent() {
    return S.agentsOpen ? S.agentViewId || "" : "";
  }

    function shownQueue() {
    return viewedAgent() ? S.agentRun?.queue || [] : S.queuedTurns;
  }

    function renderQueue() {
    if (!S.queueEl || !S.queueListEl) return;
    const focused = S.queueListEl.contains(document.activeElement) ? document.activeElement : null;
    const focusedId = focused?.closest("[data-queue-id]")?.dataset.queueId;
    const action = focused?.hasAttribute("data-queue-send") ? "data-queue-send" : focused?.hasAttribute("data-queue-edit") ? "data-queue-edit" : focused?.hasAttribute("data-queue-more") ? "data-queue-more" : "data-queue-cancel";
    const agent = Boolean(viewedAgent());
    const items = shownQueue();
    const count = items.length;
    const held = agent ? new Set() : heldIds();
    const viewport = transcript.captureThreadViewport();
    const queueTop = S.queueListEl.scrollTop;
    S.queueEl.hidden = !count;
    S.root.classList.toggle("is-queued", count > 0);
    const holdNote = S.queueEl.querySelector("[data-chat-queue-hold]");
    if (holdNote) holdNote.hidden = !items.some((item) => held.has(item.id) && !isSaved(item.id));
    if (!count) {
      S.queueListEl.innerHTML = "";
      composer.syncDockSpace();
      transcript.restoreThreadViewport(viewport);
      composer.scheduleFitChatBar();
      return;
    }
    if (!items.some((item) => item.id === S.queueMenuId && !queueItemSending(item))) S.queueMenuId = "";
    // One line per message, numbered in send order. A row names only an
    // exceptional state; a Stop hold is said once, above the rows. Edit and
    // Cancel live behind the row's menu.
    const html = items
      .map((item, index) => {
        const sending = queueItemSending(item);
        const state = recalling.has(item.id) ? "Removing…" : sending ? "Sending…" : item.immediate ? "Next" : held.has(item.id) && isSaved(item.id) ? "Saved" : "";
        return ui.queueItemHtml(item, { index, agent, open: item.id === S.queueMenuId, sending, held: held.has(item.id), streaming: Boolean(S.streaming), state, attached: item.attachments?.length || 0 });
      })
      .join("");
    const template = document.createElement("template");
    template.innerHTML = html;
    const existing = new Map([...S.queueListEl.children].map(el => [el.dataset.queueId, el]));
    const keep = new Set();
    let next = S.queueListEl.firstElementChild;
    for (const fresh of [...template.content.children]) {
      const row = existing.get(fresh.dataset.queueId) || fresh;
      if (row !== fresh) {
        row.className = fresh.className;
        row.dataset.queueIndex = fresh.dataset.queueIndex;
        row.setAttribute("aria-busy", fresh.getAttribute("aria-busy"));
        ui.patchMarkdown(row, fresh.innerHTML);
      }
      if (row !== next) S.queueListEl.insertBefore(row, next);
      next = row.nextElementSibling;
      keep.add(row);
    }
    for (const row of [...S.queueListEl.children]) if (!keep.has(row)) row.remove();
    S.queueListEl.scrollTop = queueTop;
    if (focusedId) S.queueListEl.querySelector(`[data-queue-id="${CSS.escape(focusedId)}"] [${action}]:not(:disabled)`)?.focus({ preventScroll: true });
    composer.syncDockSpace();
    transcript.restoreThreadViewport(viewport);
    composer.scheduleFitChatBar();
  }

    function enqueueTurn(text, attachments, opts) {
    const trimmed = String(text || "").trim();
    if (!trimmed && !(attachments && attachments.length)) return false;
    const item = {
      // After this browser's earlier ones: equal times would sort by random id.
      created: Math.max(Date.now(), ...S.queuedTurns.filter((entry) => !entry.remote).map((entry) => (entry.created || 0) + 1)),
      id: newSession(),
      text: trimmed,
      attachments: (attachments || []).slice(),
      immediate: Boolean(opts && opts.immediate),
    };
    S.queuedTurns.push(item);
    // Offline: the drain sends it through the same route later.
    if (persistQueue(item)) mirror(S.currentId, item).catch(() => {});
    else queueOnServer(S.currentId, item);
    renderQueue();
    return true;
  }

    // This browser's storage cannot hold it (several images, or storage is
    // blocked): only the server keeps it, as another device's message. Not
    // taken there, it goes back to the message box.
    async function queueOnServer(origin, item) {
    item.remote = true;
    if (remote.thread !== origin) remote = { thread: origin, items: [] };
    remote.items.push(item);
    let failure = null;
    const data = await mirror(origin, item).catch((error) => { failure = error; });
    if (data?.ok) return;
    if (origin === S.currentId) S.queuedTurns = S.queuedTurns.filter((entry) => entry.id !== item.id);
    try { dropItem(origin, item.id, true); } catch (_) {}
    unmirror(origin, item.id);
    renderQueue();
    returnToBox(origin, item);
    sync.showFailure("Could not queue this message", failure || new Error("An earlier message is not confirmed yet."));
  }

    // A queued message back in the composer it was typed in, after what is there now.
    function returnToBox(key, item) {
    const files = item.attachments || [];
    if (key !== draftKey()) {
      S.drafts.set(key, [S.drafts.get(key), item.text].filter(Boolean).join("\n\n"));
      if (files.length) S.draftFiles.set(key, [...(S.draftFiles.get(key) || []), ...files]);
      return;
    }
    S.input.value = [S.input.value, item.text].filter(Boolean).join("\n\n");
    S.pendingAttachments = [...S.pendingAttachments, ...files];
    composer.renderAttachList();
    S.drafts.set(key, S.input.value);
    S.input.focus();
    composer.resizeInput();
    composer.syncComposer();
  }

    // A subagent's queued message lives on its run: it is gone once the server
    // says so, not before (the subagent may be reading it).
    async function recallFollowup(item) {
    if (!item || queueItemSending(item)) return false;
    const agent = viewedAgent();
    recalling.add(item.id);
    renderQueue();
    try {
      await net.api("/chat/runs/" + encodeURIComponent(agent) + "/message/" + encodeURIComponent(item.id), { method: "DELETE" });
      if (S.agentRun && String(S.agentRun.id) === agent) S.agentRun.queue = (S.agentRun.queue || []).filter((entry) => entry.id !== item.id);
      return true;
    } catch (error) {
      sync.showFailure("Could not remove the message", error);
      return false;
    } finally {
      recalling.delete(item.id);
      renderQueue();
    }
  }

    function removeQueuedTurn(index) {
    if (viewedAgent()) return recallFollowup(shownQueue()[index]);
    if (index < 0 || index >= S.queuedTurns.length) return;
    const [item] = S.queuedTurns.splice(index, 1);
    try { dropItem(S.currentId, item.id, true); } catch (_) {
      picker.setHint("Could not save this cancellation. Keep the tab open until it reconnects.", true);
    }
    unmirror(S.currentId, item.id);
    renderQueue();
  }

    async function drainQueue(opts) {
    // An unconfirmed send goes first: its retry is the next turn here.
    if (queueDraining || traces.runIsActive(S.activeRun) || S.streaming || S.sending || S.loading || S.partialTranscript || S.pendingTurn) return;
    const held = heldForSend();
    const item = S.queuedTurns.find((entry) => !held.has(entry.id));
    if (!item || inFlight.has(item.id)) return;
    // The server starts another device's message itself, and one of ours may
    // be gone from it: wait for the list being read.
    if (!item.immediate && item.remote) return;
    if (!item.immediate && item.mirrored && (reading || stale)) { drainWaiting = true; return; }
    inFlight.add(item.id);
    renderQueue();
    queueDraining = true;
    const done = beginChange();
    const origin = S.currentId;
    const gen = S.generation;
    try {
      // A Cancel the server never saw would still send: confirm it first.
      const pending = pendingDeletes(origin);
      if (pending.length) await Promise.allSettled(pending.map(([thread, id]) => unmirror(thread, id)));
      if (origin !== S.currentId || gen !== S.generation) {
        // Another chat opened meanwhile: this item waits for its own chat.
        inFlight.delete(item.id);
        renderQueue();
        return;
      }
      if (pendingDeletes(origin).length) {
        // Still unconfirmed: hold the queue until unmirror's retry lands.
        inFlight.delete(item.id);
        drainHeld = opts || {};
        sync.showFailure("Queue paused", new Error("A cancelled message is not confirmed by the server yet. The queue waits and retries."), "queue-delete");
        renderQueue();
        return;
      }
      const ok = await send.completeTurn(item.text, item.attachments || [], { queueId: item.id, origin, queueBody: queueBody(item, { release: Boolean(item.immediate) }), follow: opts?.follow !== false });
      inFlight.delete(item.id);
      if (ok) {
        acknowledgeQueuedTurn(origin, item.id);
        composer.scheduleFitChatBar();
      } else if (origin === S.currentId) {
        // A reload may have replaced `item` meanwhile; update the shown copy.
        // Another chat open now (its own was deleted mid-send) must not get
        // this item written into its queue.
        item.immediate = false;
        for (const entry of S.queuedTurns) if (entry.id === item.id) entry.immediate = false;
        persistQueue(item);
        renderQueue();
      }
    } catch (_) {
      inFlight.delete(item.id);
      renderQueue();
    } finally {
      queueDraining = false;
      done();
      composer.resizeInput();
      sync.syncStatus();
    }
  }

  function unconfirmed() {
    if (!S.pendingTurn) return false;
    picker.setHint("Retry or discard the unconfirmed send first.", "warn");
    return true;
  }

  async function editQueuedTurn(index) {
    const agent = viewedAgent();
    const item = shownQueue()[index];
    if (!item || queueItemSending(item) || (!agent && unconfirmed())) return;
    // A queued item can start on the server even when this tab is closed.
    // Editing is never permission to send the draft already in the box.
    if (S.input.value || S.pendingAttachments.length) {
      picker.setHint("Clear the message box and attachments before editing a queued message. Ctrl+S stashes the text.", "warn");
      renderQueue();
      return;
    }
    const key = draftKey();
    if (!agent) removeQueuedTurn(index);
    else if (!(await recallFollowup(item))) return;
    // Another chat may have opened, or something been typed, while the
    // subagent's copy was withdrawn.
    returnToBox(key, item);
  }

    function queueIncomingTurn() {
    if (unconfirmed()) return;
    const text = S.input.value.trim();
    const attachments = S.pendingAttachments.slice();
    if ((!text && !attachments.length) || !S.modelId) return;
    if (window.FuseComposerSpell && FuseComposerSpell.isOpen()) return;
    transcript.dismissRecaps();
    enqueueTurn(text, attachments);
    window.fuseSound?.play("queue");
    S.input.value = "";
    S.drafts.delete(draftKey());
    S.draftFiles.delete(draftKey());
    S.pendingAttachments = [];
    composer.renderAttachList();
    if (window.FuseComposerSpell) {
      FuseComposerSpell.close();
      FuseComposerSpell.refresh();
    }
    composer.restoreEnterKeyHint();
    picker.setHint(S.streaming ? "Queued: it sends when the reply finishes." : "Queued.");
    composer.syncComposer();
    composer.resizeInput();
    sync.syncStatus();
  }

    function queueItemSending(item) {
    return Boolean(item && (item.taken || inFlight.has(item.id) || recalling.has(item.id)));
  }

    async function sendQueuedNow(item) {
    if (!item || inFlight.has(item.id) || unconfirmed()) return;
    window.fuseSound?.play("send");
    // Send now interrupts: the running reply is stopped outright (a wedged
    // worker is force-finished after the grace window), then this message
    // starts a new turn. Unlike Stop, even the subagents the reply waits on
    // and its background commands keep running and report to that turn.
    // Steering kept the old request streaming until its next tool boundary,
    // so the session the user just replaced went on producing tokens and late
    // tool calls.
    item.immediate = true;
    item.releasedAt = item.priority = Date.now();
    S.queuedTurns = [item, ...S.queuedTurns.filter((entry) => entry.id !== item.id)];
    persistQueue(item);
    // Send now is the explicit release of this message's Stop hold.
    const held = heldIds();
    held.delete(item.id);
    heldMemory.set(String(S.currentId), [...held]);
    try { localStorage.removeItem(queueHoldKey() + '.' + item.id); } catch (_) {}
    renderQueue();
    if (traces.runIsActive(S.activeRun) || S.streaming) {
      const origin = S.currentId;
      const runId = S.activeRun?.id;
      inFlight.add(item.id);
      renderQueue();
      if (runId) {
        S.sendNowRuns.add(runId);
        markCause(runId, 'send-now');
      }
      try {
        // The server starts the next queued item as this run ends: it must
        // already know this one goes first.
        await mirror(origin, item, { release: true }).catch(() => {});
        await send.stopActiveRun("reply", runId);
      } finally { inFlight.delete(item.id); }
      if (origin !== S.currentId) return;
      renderQueue();
    }
    drainQueue({ follow: false });
  }

    // Resume releases every Stop hold (not what a call saved for later): each item goes back to the server in
    // queue order (one at a time, so a later one cannot start first), then
    // the queue drains as usual.
    async function resumeQueue() {
    if (unconfirmed()) return;
    const held = heldIds();
    const ids = new Set([...held].filter((id) => !isSaved(id)));
    if (!ids.size) return;
    const origin = S.currentId;
    // Every item with the settings shown now, even if another chat opens meanwhile.
    const settings = { ...queueSettings(), release: true };
    for (const item of S.queuedTurns) if (ids.has(item.id)) {
      item.releasedAt = Date.now();
      persistQueue(item);
    }
    heldMemory.set(String(origin), [...held].filter(isSaved));
    try { for (const id of ids) localStorage.removeItem(queueHoldKey() + '.' + id); } catch (_) {}
    renderQueue();
    const done = beginChange();
    for (const item of S.queuedTurns.slice()) {
      if (ids.has(item.id) && !inFlight.has(item.id)) await mirror(origin, item, settings).catch(() => {});
    }
    done();
    if (origin === S.currentId) drainQueue({ follow: false });
  }

  return {
    acknowledgeQueuedTurn,
    drainQueue,
    editQueuedTurn,
    enqueueTurn,
    holdQueued,
    holdQueueForStop,
    loadQueue,
    mirrorsSettled,
    queueHeld,
    queueHoldKey,
    parseSlashCommand,
    queueIncomingTurn,
    queueItemSending,
    queueStoreKey,
    releaseStopHold,
    removeQueuedTurn,
    beginChange,
    renderQueue,
    resumeQueue,
    retireAcceptedQueue,
    sendQueuedNow,
    shownQueue,
    syncQueue,
  };
}
