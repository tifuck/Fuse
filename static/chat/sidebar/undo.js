// Undo/redo stacks, rewind, message editing.
import { S } from '../state.js';
import { draftKey, newSession } from '../state.js';

// A live message (including an old background call) can change in place.
// Compare its persisted fields, not its identity, before sharing a frozen row.
function unchanged(value, saved) {
  if (value === saved) return true;
  if (!value || !saved || typeof value !== "object" || typeof saved !== "object" || Array.isArray(value) !== Array.isArray(saved)) return false;
  if (Array.isArray(value)) return value.length === saved.length && value.every((item, i) => unchanged(item, saved[i]));
  const keys = Object.keys(value);
  return keys.length === Object.keys(saved).length && keys.every(key => Object.hasOwn(saved, key) && unchanged(value[key], saved[key]));
}

// String contents alone are a lower bound on JSON length. Count them while
// detaching a row, so a large chat needs no JSON just to fail a storage cap.
const snapshotChars = new WeakMap();
function snapshotRow(row) {
  let chars = 0;
  function copy(value) {
    if (typeof value === "string") chars += value.length;
    if (!value || typeof value !== "object") return value;
    const result = Array.isArray(value) ? value.slice() : { ...value };
    for (const key of Object.keys(result)) result[key] = copy(result[key]);
    return Object.freeze(result);
  }
  const saved = copy(row);
  snapshotChars.set(saved, chars);
  return saved;
}

export function snapshotJson(snap, limit, encoded) {
  if (snapshotChars.get(snap) > limit) return null;
  const text = encoded ? "[" + snap.map(row => {
    if (!encoded.has(row)) encoded.set(row, JSON.stringify(row));
    return encoded.get(row);
  }).join(",") + "]" : JSON.stringify(snap);
  snapshotChars.set(snap, text.length);
  return text.length <= limit ? text : null;
}

const historyWrites = new Map();

function dropLastTurn(list) {
  const next = list.slice();
  if (!next.length) return next;
  if (next[next.length - 1].role === "assistant") next.pop();
  if (next.length && next[next.length - 1].role === "user") next.pop();
  else if (next.length === list.length) next.pop();
  return next;
}

function askConfirm(message, opts) {
  if (typeof window.fuseConfirm === "function") return window.fuseConfirm(message, opts);
  return Promise.resolve(window.confirm(message));
}

export function createUndo(ctx) {
  const { artifacts, composer, context, net, picker, sync, traces, transcript, turns } = ctx;
    function resetHistoryStacks() {
    S.historyTail = null;
    S.historyStart = null;
    S.historyMedia = [];
    S.undoStack = [];
    S.redoStack = [];
    composer.closeSlash();
    turns.closeRewind();
  }

    function historyKey(id) {
    return S.STORE_UNDO + String(id || "");
  }

    function saveHistoryStacks() {
    if (!S.currentId) return;
    const id = S.currentId;
    const key = historyKey(id);
    const fallbackRevision = S.historyRevision;
    clearTimeout(historyWrites.get(key));
    const undo = S.undoStack.slice(-12), redo = S.redoStack.slice(-12);
    if (S.historyStart != null) {
      // Opaque inverse commands, never serialized messages.
      try { sessionStorage.setItem(key, JSON.stringify({ revision: S.historyRevision, u: undo, r: redo })); } catch (_) {}
      return;
    }
    // Persistence is best effort; never serialize twelve multi-megabyte
    // transcripts synchronously in a Send handler. Keep in-memory undo intact.
    historyWrites.set(key, setTimeout(() => {
      historyWrites.delete(key);
      const revision = S.currentId === id ? S.historyRevision : fallbackRevision;
      try {
        let remaining = 1000000;
        // Encode shared rows once per write, without keeping a second copy in memory.
        const encoded = new Map();
        const bounded = stack => {
          const rows = [];
          for (let i = stack.length - 1; i >= 0; i--) {
            const row = snapshotJson(stack[i], remaining, encoded);
            if (!row) break;
            remaining -= row.length;
            rows.unshift(row);
          }
          return "[" + rows.join(",") + "]";
        };
        sessionStorage.setItem(key, '{"revision":' + JSON.stringify(revision ?? null) + ',"u":' + bounded(undo) + ',"r":' + bounded(redo) + '}');
      } catch (_) {}
    }, 250));
  }

    function dropHistoryStacks(id) {
    if (!id) return;
    clearTimeout(historyWrites.get(historyKey(id)));
    historyWrites.delete(historyKey(id));
    try { sessionStorage.removeItem(historyKey(id)); } catch (_) {}
  }

    function loadHistoryStacks() {
    S.undoStack = [];
    S.redoStack = [];
    composer.closeSlash();
    turns.closeRewind();
    S.historyRevision = S.serverRevision;
    if (!S.currentId) return;
    try {
      const raw = sessionStorage.getItem(historyKey(S.currentId));
      if (!raw) return;
      const data = JSON.parse(raw);
      // A stored revision gate only stacks this code saved. Legacy entries
      // carry none: keep them and let the restore lineage rule constrain use.
      if (data.revision != null && data.revision !== S.serverRevision) { dropHistoryStacks(S.currentId); return; }
      if (S.historyStart != null) {
        const command = item => item && (typeof item.restore === "string" || typeof item.cut === "string");
        S.undoStack = data.u.filter(command).slice(-12);
        S.redoStack = data.r.filter(command).slice(-12);
        return;
      }
      // JSON.parse already detached these rows from the live transcript.
      if (Array.isArray(data.u)) S.undoStack = data.u.filter(Array.isArray).slice(-12);
      if (Array.isArray(data.r)) S.redoStack = data.r.filter(Array.isArray).slice(-12);
    } catch (_) {
      S.undoStack = [];
      S.redoStack = [];
    }
  }

    function snapshotMessages(end) {
    const previous = S.redoStack.at(-1) || S.undoStack.at(-1);
    let chars = 0;
    const rows = traces.serialMessages();
    if (end != null) rows.length = end;
    const snap = rows.map((row, i) => {
      const prior = previous?.[i];
      const saved = snapshotChars.has(prior) && unchanged(row, prior) ? prior : snapshotRow(row);
      chars += snapshotChars.get(saved);
      return saved;
    });
    snapshotChars.set(snap, chars);
    return snap;
  }

    // A snapshot may only be restored onto a transcript it still describes.
    // Each pushed snapshot carries the message ids this tab had acknowledged
    // at push time (`_fuseKnownIds`, non-enumerable, in-memory only): undo
    // applies while nothing unknown arrived since (another tab's turns, a
    // replacement run), so a stale snapshot can never delete newer turns.
    // Loaded snapshots have no tag; for them the target must contain every
    // live row in order (restore) or be a prefix of the live ids (tail
    // truncation) — both already gated by the historyRevision freshness check.
    const lineageIds = (list) => list.map((msg) => msg.id || "");
    const isPrefixOf = (prefix, full) => prefix.length <= full.length && prefix.every((id, i) => full[i] === id);
    const isSubsequenceOf = (inner, outer) => {
      if (inner.length > outer.length) return false;
      let i = 0;
      for (const id of outer) if (i < inner.length && id === inner[i]) i += 1;
      return i === inner.length;
    };
    const tagKnownIds = (snap) => {
      if (!Array.isArray(snap) || S.partialTranscript) return snap;
      try {
        // Match serialMessages' role and id rules without rebuilding tool traces.
        const ids = [];
        for (const msg of S.messages) {
          if (msg?.role === "user" || msg?.role === "assistant") ids.push(msg.id ||= newSession());
        }
        Object.defineProperty(snap, "_fuseKnownIds", { value: ids, enumerable: false });
      } catch (_) {}
      return snap;
    };
    const knownIdsOf = (snap) => {
      const known = snap && snap._fuseKnownIds;
      return Array.isArray(known) ? known : null;
    };
    const restorable = (snap, currentIds) => {
      const known = knownIdsOf(snap);
      if (known) return isSubsequenceOf(currentIds, known);
      // No provenance tag (loaded stack, already gated by historyRevision):
      // the target must either contain every live row (restore) or be a
      // prefix of it (tail truncation).
      const targetIds = lineageIds(snap);
      return isSubsequenceOf(currentIds, targetIds) || isPrefixOf(targetIds, currentIds);
    };

    function rememberUndo(snap) {
    if (!snap || S.partialTranscript) return;
    if (S.historyStart != null) {
      if (Array.isArray(snap) || snap.end !== (S.messages.at(-1)?.id ?? null)) return;
      S.historyRevision = S.serverRevision;
      S.undoStack.push(snap);
    } else S.undoStack.push(tagKnownIds(snap));
    if (S.undoStack.length > 40) S.undoStack.shift();
    S.redoStack = [];
    saveHistoryStacks();
  }

    // A turn accepted before the prefix arrived has no pre-send snapshot.
    // Rebuild it only when the complete transcript ends in that exact turn.
    function finishAppends() {
    const appends = S.historyTail?.appends;
    S.historyTail = null;
    if (!appends?.length) return;
    const last = appends.at(-1);
    if (last.from + last.ids.length !== S.messages.length ||
        appends.some(({ from, ids }) => ids.some((id, i) => !id || S.messages[from + i]?.id !== id))) {
      S.undoStack = [];
      S.redoStack = [];
      saveHistoryStacks();
      return;
    }
    for (const { from } of appends) rememberUndo(snapshotMessages(from));
  }

  // Retry a lost acknowledgement with exactly the same command. Never
  // retarget an edit onto a newer branch following a revision conflict.
  async function applyHistory(action, origin, gen) {
    const body = JSON.stringify({ history: action, expected_revision: S.serverRevision, command_id: newSession() });
    const path = `/chat/threads/${origin}?pack=1&window=${action.detach ? S.messages.length : 16}`;
    const send = () => net.api(path, { method: "PATCH", body });
    const task = S.saveChain.then(send).catch(error => {
      if (net.isTransportError(error) && gen === S.generation && origin === S.currentId) return send();
      throw error;
    });
    S.saveChain = task.catch(() => {});
    const updated = net.unpackThread(await task);
    if (gen !== S.generation || origin !== S.currentId) return null;
    if (updated.revision < S.serverRevision) {
      await sync.reconcileThread();
      return null;
    }
    sync.acceptThread(updated);
    if (!updated.inverse) {
      S.undoStack = [];
      S.redoStack = [];
      dropHistoryStacks(origin);
      return null;
    }
    S.historyRevision = S.serverRevision;
    return updated.inverse;
  }

    async function undoConversation(times = 1) {
    if (traces.runIsActive(S.activeRun) || S.sending) {
      picker.setHint("Wait for the reply to finish.", "warn");
      return;
    }
    if (S.loading || S.partialTranscript) {
      picker.setHint("This chat is still loading. Try again in a moment.");
      return;
    }
    if (!net.requireLive()) return;
    if (!S.messages.length && !S.undoStack.length) {
      picker.setHint("Nothing to undo.");
      return;
    }
    const origin = S.currentId;
    const gen = S.generation;
    if (turns.parseSlashCommand(S.input.value)?.name === "undo") {
      S.input.value = "";
      S.drafts.set(origin, "");
      composer.resizeInput();
      composer.syncEmptyComposer();
    }
    // Nothing after the handoff yet: undo the compaction itself.
    const cut = S.contextCut;
    if (times === 1 && cut && !cut.include && S.messages.at(-1)?.id === cut.id) return undoCompaction();
    const draft = S.input.value;
    const draftVersion = S.composerVersion;
    const marks = artifacts.versionMarks();
    let restored;
    let retried = false;
    S.sending = true;
    composer.syncComposer();
    try {
      await sync.flushPending();
      for (let i = 0; i < times; i += 1) {
        if (gen !== S.generation || origin !== S.currentId || traces.runIsActive(S.activeRun)) break;
        if (S.historyStart != null) {
          const end = S.messages.at(-1)?.id ?? null;
          if (S.undoStack.length && S.undoStack.at(-1).end !== end) S.undoStack = [];
          const point = S.undoStack.at(-1);
          const action = point || { cut: S.messages[dropLastTurn(S.messages).length]?.id, end };
          if (!point && !action.cut) break;
          const target = action.cut && S.messages.find(m => m.id === action.cut);
          let inverse;
          try { inverse = await applyHistory(action, origin, gen); }
          catch (error) {
            if (error.status === 410) { S.undoStack.pop(); saveHistoryStacks(); }
            if (error.status !== 409 || retried) throw error;
            retried = true;
            await sync.reconcileThread();
            if (end !== (S.messages.at(-1)?.id ?? null)) throw error;
            i -= 1;
            continue;
          }
          if (!inverse) break;
          if (point) S.undoStack.pop();
          S.redoStack.push(inverse);
          saveHistoryStacks();
          if (target?.role === "user" && !target.auto) restored = target.content || "";
          picker.setHint(S.messages.length ? "Undid last turn." : "Chat cleared.");
          continue;
        }
        const current = snapshotMessages();
        const currentIds = lineageIds(current);
        // Rows this tab never saw (a steer, a wake turn, another tab's
        // turn) make every older undo point stale: undo the last turn.
        if (S.undoStack.length && !restorable(S.undoStack.at(-1), currentIds)) {
          S.undoStack = [];
          saveHistoryStacks();
        }
        const stacked = S.undoStack.length > 0;
        const previous = stacked ? S.undoStack.at(-1) : dropLastTurn(current);
        if (!stacked && previous.length === current.length) break;
        const retained = new Set(previous.map(msg => msg.id));
        const removed = current.findLast(msg => msg.role === "user" && !msg.auto && !retained.has(msg.id));
        const payload = { messages: previous, expected_revision: S.serverRevision, command_id: newSession() };
        const task = S.saveChain.then(() => net.api("/chat/threads/" + origin + "?pack=1", {
          method: "PATCH",
          body: JSON.stringify(payload),
        }));
        S.saveChain = task.catch(() => {});
        let updated;
        try {
          updated = await task;
        } catch (error) {
          // A write this tab had not heard of yet (a title, a compaction):
          // take the latest state and undo against it once more.
          if (error.status !== 409 || retried) throw error;
          retried = true;
          await sync.reconcileThread();
          i -= 1;
          continue;
        }
        if (gen !== S.generation || origin !== S.currentId) break;
        if (stacked) S.undoStack.pop();
        sync.acceptThread(net.unpackThread(updated));
        // Tag after acceptance: the ids this operation produced are known, so
        // its own inverse stays eligible while anything foreign still refuses.
        S.redoStack.push(tagKnownIds(current));
        S.historyRevision = S.serverRevision;
        saveHistoryStacks();
        context.recountLocalContext();
        if (removed) restored = removed.content || "";
        picker.setHint(previous.length ? "Undid last turn." : "Chat cleared.");
      }
      if (gen === S.generation && origin === S.currentId) artifacts.offerRestore(marks);
    } catch (error) {
      if (gen === S.generation && origin === S.currentId) {
        await sync.reconcileThread().catch(() => {});
        if (net.isTransportError(error)) net.markDisconnected();
        sync.showFailure("Could not confirm the undo", error);
      }
    } finally {
      S.sending = false;
      if (gen === S.generation && origin === S.currentId && restored !== undefined &&
          S.composerVersion === draftVersion && S.input.value === draft && !draft) {
        S.input.value = restored;
        S.drafts.set(origin, restored);
        composer.closeSlash();
        if (window.FuseComposerSpell) {
          FuseComposerSpell.close();
          FuseComposerSpell.refresh();
        }
        composer.resizeInput();
        composer.syncEmptyComposer();
        context.syncContextMeter();
        S.input.focus();
        S.input.setSelectionRange(S.input.value.length, S.input.value.length);
      }
      composer.syncComposer();
      sync.syncStatus();
      if (gen === S.generation && !S.streaming) turns.drainQueue();
    }
  }

    // Drops the latest compaction: the chat shows (and replays) the turns its
  // handoff replaced again. The transcript itself never changed.
  async function undoCompaction() {
    const origin = S.currentId;
    S.sending = true;
    composer.syncComposer();
    try {
      await sync.flushPending();
      if (origin !== S.currentId) return;
      const data = await net.api("/chat/threads/" + origin + "/compact/undo", {
        method: "POST",
        body: JSON.stringify({ expected_revision: S.serverRevision }),
      });
      if (origin !== S.currentId) return;
      if (data && data.thread) sync.acceptThread(data.thread);
      S.historyRevision = S.serverRevision;
      saveHistoryStacks();
      picker.setHint("Compaction undone.");
    } catch (error) {
      if (origin === S.currentId) {
        await sync.reconcileThread().catch(() => {});
        sync.showFailure("Could not undo the compaction", error);
      }
    } finally {
      S.sending = false;
      composer.syncComposer();
      sync.syncStatus();
    }
  }

    async function redoConversation() {
    if (traces.runIsActive(S.activeRun) || S.sending) {
      picker.setHint("Wait for the reply to finish.", "warn");
      return;
    }
    if (S.loading || S.partialTranscript) {
      picker.setHint("This chat is still loading. Try again in a moment.");
      return;
    }
    if (!net.requireLive()) return;
    // Captured before the flush: a chat opened meanwhile has its own stack.
    const origin = S.currentId, gen = S.generation;
    S.sending = true;
    composer.syncComposer();
    try {
      await sync.flushPending();
      if (origin !== S.currentId || gen !== S.generation) return;
      if (!S.redoStack.length) {
        picker.setHint("Nothing to redo.");
        return;
      }
      if (S.historyStart != null) {
        const action = S.redoStack.at(-1);
        if (action.end !== (S.messages.at(-1)?.id ?? null)) {
          S.redoStack = [];
          saveHistoryStacks();
          return picker.setHint("History changed elsewhere; that redo point is no longer valid.", "warn");
        }
        const inverse = await applyHistory(action, origin, gen);
        if (!inverse) return;
        S.redoStack.pop();
        S.undoStack.push(inverse);
        saveHistoryStacks();
        picker.setHint("Redid.");
        return;
      }
      let current, next, updated;
      for (let attempt = 0; ; attempt += 1) {
        current = snapshotMessages();
        next = S.redoStack.at(-1);
        if (!restorable(next, lineageIds(current))) {
          S.redoStack.pop();
          saveHistoryStacks();
          picker.setHint("History changed elsewhere; that redo point is no longer valid.", "warn");
          return;
        }
        try {
          const task = S.saveChain.then(() => net.api('/chat/threads/' + origin + '?pack=1', { method: 'PATCH', body: JSON.stringify({
            messages: next, expected_revision: S.serverRevision, command_id: newSession(),
          }) }));
          S.saveChain = task.catch(() => {});
          updated = await task;
          break;
        } catch (error) {
          // As in undoConversation: one retry against the latest state.
          if (error.status !== 409 || attempt) throw error;
          await sync.reconcileThread();
          if (origin !== S.currentId || gen !== S.generation || traces.runIsActive(S.activeRun)) return;
        }
      }
      if (origin !== S.currentId || gen !== S.generation) return;
      sync.acceptThread(net.unpackThread(updated));
      // Tag after acceptance (see undoConversation): the redo's own output
      // must count as known for its inverse undo.
      S.undoStack.push(tagKnownIds(current));
      S.redoStack.pop();
      S.historyRevision = S.serverRevision;
      saveHistoryStacks();
      picker.setHint('Redid.');
    } catch (error) {
      if (origin === S.currentId && gen === S.generation) {
        await sync.reconcileThread().catch(() => {});
        if (error.status === 410) { S.redoStack.pop(); saveHistoryStacks(); }
        sync.showFailure("Could not confirm the redo", error);
      }
    } finally {
      S.sending = false;
      composer.syncComposer();
      sync.syncStatus();
      if (gen === S.generation && !S.streaming) turns.drainQueue();
    }
  }

  async function editHistory(action, hint) {
    const origin = S.currentId, gen = S.generation;
    const end = S.messages.at(-1)?.id ?? null;
    const marks = artifacts.versionMarks();
    S.sending = true;
    composer.syncComposer();
    try {
      await sync.flushPending();
      if (gen !== S.generation || origin !== S.currentId || traces.runIsActive(S.activeRun)) return false;
      const inverse = await applyHistory({ ...action, end }, origin, gen);
      if (!inverse) return false;
      rememberUndo(inverse);
      artifacts.offerRestore(marks);
      picker.setHint(hint);
      return true;
    } catch (error) {
      if (gen === S.generation && origin === S.currentId) {
        await sync.reconcileThread().catch(() => {});
        sync.showFailure("Could not confirm the edit", error);
      }
      return false;
    } finally {
      S.sending = false;
      composer.syncComposer();
      sync.syncStatus();
    }
  }

    function mutateTranscript(fn, hint, action) {
    if (traces.runIsActive(S.activeRun) || S.sending) {
      picker.setHint("Wait for the reply to finish.", "warn");
      return false;
    }
    if (S.loading || S.partialTranscript) {
      picker.setHint("This chat is still loading. Try again in a moment.");
      return false;
    }
    if (!net.requireLive()) return false;
    if (S.historyStart != null) return editHistory(action, hint);
    rememberUndo(snapshotMessages());
    const marks = artifacts.versionMarks();
    fn();
    composer.persist(true);
    transcript.paint();
    context.recountLocalContext();
    artifacts.rememberLatestArtifact();
    artifacts.offerRestore(marks);
    if (hint) picker.setHint(hint);
    return true;
  }

    async function rewindTo(index) {
    if (traces.runIsActive(S.activeRun) || S.sending) return;
    if (!net.requireLive()) return;
    const msg = S.messages[index];
    if (!msg || msg.role !== "user") return;
    const text = msg.content || "";
    const kept = Array.isArray(msg.attachments) ? msg.attachments.slice() : [];
    turns.closeRewind();
    const gen = S.generation, draft = S.input.value;
    if (!await mutateTranscript(() => {
      S.messages = S.messages.slice(0, index);
    }, "Rewound. Edit and send, or keep going.", { cut: msg.id })) return;
    if (gen !== S.generation || S.input.value !== draft) return;
    const fresh = S.pendingAttachments.filter(
      (att) => !kept.some((other) => String(other.id || "") && String(other.id) === String(att.id))
    );
    const merged = kept.concat(fresh);
    S.pendingAttachments = merged.slice(0, S.ATTACH_MAX);
    if (merged.length > S.ATTACH_MAX) {
      picker.setHint("Up to " + S.ATTACH_MAX + " attachments stay in the composer; some were left out.", "warn");
    }
    S.input.value = text;
    S.drafts.set(draftKey(), text);
    composer.renderAttachList();
    composer.resizeInput();
    composer.syncComposer();
    S.input.focus();
  }

  return {
    dropHistoryStacks,
    finishAppends,
    loadHistoryStacks,
    mutateTranscript,
    redoConversation,
    rememberUndo,
    resetHistoryStacks,
    rewindTo,
    saveHistoryStacks,
    snapshotMessages,
    undoConversation,
    askConfirm,
  };
}

export { askConfirm };
