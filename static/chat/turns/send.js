// Send path: slash parse, complete, stop, retry, rewind.
import { S, draftKey } from '../state.js';
import { fromHtml } from '../core.js';
import { newSession } from '../state.js';
import { claimPoolChoice } from '../poolbadge.js';

// These commands are dispatched locally, never queued as model input.
const LOCAL_SLASH = new Set(["thinking", "help", "permissions", "undo", "compact", "artifacts", "prompts", "theme"]);

// Attachments are flat records. A retry may be a copy from sessionStorage;
// neither the same id with different bytes nor a newly attached copy is it.
function sameAttachment(a, b) {
  return a === b || Boolean(a && b && Object.keys(a).length === Object.keys(b).length &&
    Object.keys(a).every((key) => Object.hasOwn(b, key) && a[key] === b[key]));
}

export function createSend(ctx) {
  const { composer, context, net, overlays, panels, picker, queue, sidebar, sync, traces, transcript, ui } = ctx;
    function closeRewind() {
    const wasOpen = S.rewindPanel && !S.rewindPanel.hidden;
    const hadFocus = wasOpen && S.rewindPanel.contains(document.activeElement);
    if (S.rewindPanel) S.rewindPanel.hidden = true;
    if (S.rewindList) S.rewindList.innerHTML = "";
    if (wasOpen) {
      overlays.armOverlayGhost(S.rewindClose);
      overlays.overlayDrop("rewind");
      if (hadFocus) S.input.focus({ preventScroll: true });
    }
  }

    async function openRewind() {
    if (!S.rewindPanel || !S.rewindList) return;
    if (S.partialTranscript) return picker.setHint("This chat is still loading. Try again in a moment.");
    if (traces.runIsActive(S.activeRun) || S.sending) return;
    if (!net.requireLive()) return;
    if (S.historyStart && !await sidebar.loadHistoryUntil(() => false)) return;
    if (traces.runIsActive(S.activeRun) || S.sending) return;
    composer.closeSlash();
    overlays.overlayPush("rewind");
    const prompts = S.messages
      .map((msg, index) => ({ msg, index }))
      .filter((item) => item.msg.role === "user");
    S.rewindPanel.hidden = false;
    S.rewindList.innerHTML = ui.rewindListHtml(prompts.slice().reverse().map((item) => ({
      index: item.index,
      preview: String(item.msg.content || "").replace(/\s+/g, " ").trim() || "(empty)",
      after: S.messages.length - item.index - 1,
    })));
    S.rewindList.onclick = (event) => {
      const pick = event.target.closest("[data-rewind-index]");
      if (pick) sidebar.rewindTo(Number(pick.dataset.rewindIndex));
    };
    S.rewindList.querySelector("[data-rewind-index]")?.focus({ preventScroll: true });
  }

    function retryAssistant(index) {
    if (traces.runIsActive(S.activeRun) || S.sending || S.messages[index - 1]?.role !== "user") return;
    // Only the final turn is retryable; anything earlier would drop later turns.
    if (index < S.messages.length - 1) return;
    if (S.partialTranscript) return picker.setHint("This chat is still loading. Try again in a moment.");
    const previous = S.messages[index - 1];
    const snap = S.historyStart == null ? sidebar.snapshotMessages() : null;

    completeTurn(previous.content, previous.attachments || [], { undoSnap: snap, truncatedTo: (S.historyStart || 0) + index - 1, progress: "Retrying…" });
  }

    function retryLastTurn() {
    if (traces.runIsActive(S.activeRun) || S.sending) {
      picker.setHint("Wait for the reply to finish.", "warn");
      return;
    }
    if (!net.requireLive()) return;
    const last = S.messages.at(-1);
    if (!last) {
      picker.setHint("Nothing to retry.");
      return;
    }
    const index = last.role === "assistant" ? S.messages.length - 1 : S.messages.length;
    if (S.messages[index - 1]?.role !== "user") {
      picker.setHint("Nothing to retry.");
      return;
    }
    retryAssistant(index);
  }

    // Picks a failed final turn back up. The failed run's provider history
    // (tool calls and results) is retained, so the model sees the work it
    // already did; Retry instead drops the turn and replays the prompt.
    function continueAssistant() {
    if (traces.runIsActive(S.activeRun) || S.sending) {
      picker.setHint("Wait for the reply to finish.", "warn");
      return;
    }
    const last = S.messages.at(-1);
    if (last?.role !== "assistant" || !last.error) return;
    completeTurn("Continue from where you stopped. The previous attempt ended with an error; do not redo work that already completed.", [], { progress: "Continuing…" });
  }

    async function stopActiveRun(scope, id) {
    // Only the run the user asked to stop; Stop all still stops its subagents
    // when the reply ended meanwhile.
    if (!id || (S.activeRun?.id !== id && scope !== "all")) return;
    const stoppedAt = Date.now();
    // Hold before the request: its reconcile must not drain the queue.
    const hold = queue.holdQueueForStop(id);
    const done = queue.beginChange();
    if (S.activeRun?.id === id) {
      S.stoppingRunId = id;
      S.activeRun.cancel_requested = true;
    }
    // Held until the run leaves the active state (status.setRunning).
    picker.holdHint("stop:" + id, "Stopping…");
    sync.setRunning();
    try {
      // The Stop holds what the server has queued; let in-flight copies land.
      await queue.mirrorsSettled();
      const data = await net.api("/chat/runs/" + encodeURIComponent(id) + "/cancel" + (scope ? "?scope=" + scope : ""), { method: "POST", body: JSON.stringify({ held_before: stoppedAt }) });
      sync.applyCancelResult(data, id);
    } catch (error) {
      picker.releaseHint("stop:" + id);
      sync.showFailure("Could not stop", error);
      queue.releaseStopHold(hold);
      if (S.activeRun?.id === id) {
        if (S.stoppingRunId === id) S.stoppingRunId = "";
        S.activeRun.cancel_requested = false;
        sync.setRunning();
      }
    }
    done();
    await sync.reconcileThread().catch(() => {});
  }

    // Stop ends the main agent's turn; background subagents keep running, as
    // after Claude Code's Esc. While some run, ask whether they stop too.
    async function requestStop() {
    const id = S.activeRun?.id;
    const running = S.agentsRows.filter((row) => row.background && !row.cancel_requested && ["queued", "running"].includes(row.status)).length;
    if (!id || !running || typeof window.fuseChoose !== "function") {
      window.fuseSound?.play("stop");
      return stopActiveRun("", id);
    }
    const one = running === 1;
    const choice = await window.fuseChoose(
      `Stop the main agent?\n${running} background subagent${one ? " is" : "s are"} still running. ` +
      `${one ? "It keeps" : "They keep"} working unless you choose Stop all.`,
      [{ label: "Stop main agent", value: "main" }, { label: "Stop all", value: "all", danger: true }],
    );
    if (!choice) return;
    window.fuseSound?.play(choice === "all" ? "stopAll" : "stop");
    await stopActiveRun(choice === "all" ? "all" : "", id);
  }

    async function send() {
    const text = S.input.value.trim();
    const local = queue.parseSlashCommand(text);
    if (local && LOCAL_SLASH.has(local.name)) {
      composer.closeSlash();
      composer.runSlash(local.name, local.arg);
      return;
    }
    if (traces.runIsActive(S.activeRun)) {
      if (text || S.pendingAttachments.length) {
        // Composer has content: the button is Send and queues the turn,
        // exactly like Enter. Clear the box first to reach Stop again.
        if (window.FuseComposerSpell) FuseComposerSpell.close();
        composer.closeSlash();
        composer.restoreEnterKeyHint();
        queue.queueIncomingTurn();
        return;
      }
      if (window.FuseComposerSpell) FuseComposerSpell.close();
      composer.closeSlash();
      composer.restoreEnterKeyHint();
      await requestStop();
      return;
    }
    if (window.FuseComposerSpell && FuseComposerSpell.isOpen()) return;
    if (composer.extraPaletteOpen()) {
      composer.acceptCurrentPalette();
      return;
    }
    if (!text && !S.pendingAttachments.length) return;
    const slash = queue.parseSlashCommand(text);
    if (slash) {
      composer.closeSlash();
      composer.runSlash(slash.name, slash.arg);
      return;
    }
    if (S.slashMenu && !S.slashMenu.hidden && S.slashKind === "slash") {
      const items = composer.filteredSlash();
      if (items[S.slashIndex]) {
        composer.acceptSlash(items[S.slashIndex]);
        return;
      }
    }
    const query = composer.slashQuery();
    if (query && !query.name) {
      composer.renderSlash();
      return;
    }
    // Choose a model first: the picker opens, and the pick sends this.
    if (!S.modelId) {
      picker.askForModel(true);
      return;
    }
    const invoke = composer.skillInvokeFromText(text);
    completeTurn(text, null, invoke ? { invoke_skill: invoke } : undefined);
  }

    // A turn's reply (?tail=1) holds only the turn's own messages, from
    // messages_from on, written on the transcript at base_revision. They follow
    // this view's messages when it still shows that transcript; else null, and
    // the thread is read whole.
    function withTranscript(thread) {
    if (thread.messages_from == null) return thread;
    const { messages_from: from, base_revision: base, after_id: after, ...rest } = thread;
    if (Number(base) !== Number(S.serverRevision)) return null;
    if (S.partialTranscript) {
      // Only a proved append can extend a tail. It stays partial until
      // openThread joins the prefix or reconcileThread reads a full copy.
      const tail = S.historyTail;
      if (!tail?.waiting || base !== tail.revision || thread.revision !== base + 1 || thread.id !== S.currentId ||
          from !== tail.offset + S.messages.length || !after || after !== S.messages.at(-1)?.id) return null;
      tail.revision = thread.revision;
      tail.appends.push({ from, ids: thread.messages.map(msg => msg.id) });
      return { ...rest, partial: true, messages: S.messages.concat(thread.messages) };
    }
    const local = from - (S.historyStart || 0);
    if (local < 0 || local > S.messages.length || (from > 0 && S.messages[local - 1]?.id !== after)) return null;
    const messages = S.messages.slice(0, local);
    messages.push(...thread.messages);
    return { ...rest, messages, history_start: S.historyStart, history_media: S.historyMedia };
  }

    async function completeTurn(text, extraAttachments, opts) {
    const usedPending = extraAttachments == null;
    const attachments = usedPending ? S.pendingAttachments.slice() : extraAttachments.slice();
    if (S.sending || S.loading || (traces.runIsActive(S.activeRun) && !S.pendingTurn)) return;
    if (S.partialTranscript && (opts?.truncatedTo != null || S.pendingTurn?.body.replace_from != null || opts?.queueBody)) {
      picker.setHint("This chat is still loading. Try again in a moment.");
      return false;
    }
    // A queued item goes only into the chat it was queued in.
    if (opts?.origin != null && opts.origin !== S.currentId) return false;
    if (!net.requireLive()) return;
    if (!(text || "").trim() && !attachments.length) return;
    // Queued items and an unconfirmed send carry their own model.
    if (!S.modelId && !opts?.queueBody && !S.pendingTurn) {
      picker.askForModel(false);
      return;
    }
    transcript.dismissRecaps();
    // An append must not supersede the download it still needs.
    if (!S.partialTranscript) S.navigation += 1;
    const gen = S.generation;
    const origin = S.currentId;
    const originDraft = draftKey();
    const retrying = Boolean(S.pendingTurn);
    const settings = { model: S.modelId, tools: panels.enabledTools(), context: S.threadContext };
    S.sending = true;
    // A queue drain starts its turn on its own; Send now played its own sound.
    if (!opts?.queueId) window.fuseSound?.play("send");
    // Retry, edit and continue replace history, so they say so until the
    // replacement turn is accepted; the live status line takes over from there.
    if (opts?.progress) picker.holdHint("turn", opts.progress);
    // Only composer sends own the composer. Edits and retries carry their own
    // text and must not overwrite an unrelated draft.
    const ownsComposer = !opts?.queueId && usedPending && !opts?.undoSnap;
    if (ownsComposer) {
      S.input.value = text;
      S.drafts.set(originDraft, text);
      // Keys typed meanwhile would join the sent text and keep it in the box
      // after the send lands; read-only keeps the focus and the caret.
      S.input.readOnly = true;
    }
    // Show local feedback before copying history or waiting for HTTP. This is
    // deliberately outside the durable transcript: retries keep their command
    // identity, and a failed request never leaves a phantom saved message.
    const pending = fromHtml(ui.pendingSendHtml(text || `${attachments.length} attachment(s)`, attachments));
    S.log.after(pending);
    S.pendingSend = pending;
    transcript.setActive(true);
    // The box keeps the sent text and files (they are the retry) but looks
    // emptied at once, so it does not shrink a beat later under the reply.
    if (ownsComposer || (opts?.clearComposer && S.input.value === text)) S.root.classList.add("is-composer-sent");
    ui.syncLiveDock();
    window.fuseAnnounce?.("Sending");
    // The dock's height with the sent text gone, before the scroll measures it.
    composer.resizeInput();
    // Send now from the queue keeps a paused reader's position: the interrupt
    // transition must not yank the viewport to the bottom.
    if (!opts || opts.follow !== false) {
      S.stickToBottom = true;
      transcript.scrollThread();
    }
    composer.syncComposer();
    try {
      await new Promise(resolve => {
        const timer = setTimeout(resolve, 100);
        requestAnimationFrame(() => setTimeout(() => { clearTimeout(timer); resolve(); }, 0));
      });
      if (gen !== S.generation) return;
      // A retry uses the saved pre-send transcript. A reload above the storage
      // cap has only the request, so take the usual snapshot before flushing.
      const queued = opts?.queueBody;
      const retrySnap = !queued && S.pendingTurn?.undoSnap;
      const undoSnap = opts?.undoSnap || (retrySnap || S.partialTranscript || S.historyStart != null ? null : sidebar.snapshotMessages());
      await sync.flushPending();
      if (gen !== S.generation) return;

      if (!S.currentId) {
        S.pendingCreate ||= sidebar.bindCreatePayload({ ...settings, messages: [], command_id: newSession() });
        const created = await net.api("/chat/threads", { method: "POST", headers: { "X-Fuse-History": "1" }, body: JSON.stringify(S.pendingCreate) });
        if (gen !== S.generation) return;
        // If memory_off changed after an unconfirmed create kept S.pendingCreate,
        // apply it to the created thread before starting the first turn (fail closed).
        if (Boolean(created.memory_off) !== Boolean(S.threadMemoryOff)) {
          const patched = await net.api(`/chat/threads/${encodeURIComponent(created.id)}`, {
            method: "PATCH",
            body: JSON.stringify({ memory_off: Boolean(S.threadMemoryOff), expected_revision: created.revision }),
          });
          if (gen !== S.generation) return;
          if (patched && patched.revision != null) created.revision = patched.revision;
          created.memory_off = Boolean(patched ? patched.memory_off : S.threadMemoryOff);
        }
        const createdDraft = draftKey();
        S.currentId = created.id;
        S.serverRevision = created.revision;
        S.historyStart = created.history_start ?? null;
        S.pendingCreate = null;
        S.pendingProject = null;
        // Files still being read for that unsent chat follow it here.
        S.createdFrom = { key: createdDraft, id: created.id };
        // The thread exists, but its first turn can still be refused. Move
        // the draft now and clear it only once the turn is acknowledged.
        S.drafts.set(created.id, S.input.value);
        S.draftFiles.set(created.id, S.pendingAttachments);
        S.drafts.delete(createdDraft);
        S.draftFiles.delete(createdDraft);
        sidebar.upsertLocal(created);
        sync.setThreadUrl(S.currentId);
        await claimPoolChoice();
        if (gen !== S.generation) return;
      }
      const prior = S.pendingTurn;
      const files = prior?.body.attachments || [];
      if (prior && (prior.id !== S.currentId || prior.body.text !== text || prior.body.replace_from !== opts?.truncatedTo ||
          files.length !== attachments.length || !files.every((file, i) => sameAttachment(file, attachments[i])))) {
        throw Object.assign(new Error("A previous send is unconfirmed. Retry its original text and attachments before sending another message."), { local: true });
      }
      // Queued items go through the server's copy (app/chat_queue.py): one
      // start path whether or not a tab is open, and the item itself is the
      // retry state, so it never becomes this tab's unconfirmed send.
      if (!queued && !prior) sync.setPendingTurn({
        id: S.currentId,
        // An unconfirmed send may have been discarded during the flush.
        undoSnap: S.historyStart != null ? null : undoSnap || (S.partialTranscript ? null : sidebar.snapshotMessages()),
        body: {
          text,
          attachments,
          reasoning_effort: picker.currentEffort(),
          model: S.modelId,
          tools: panels.enabledTools(),
          context: S.threadContext,
          expected_revision: S.serverRevision,
          ...(opts?.truncatedTo != null ? { replace_from: opts.truncatedTo } : {}),
          command_id: (opts && opts.commandId) || newSession(),
          ...(opts && opts.invoke_skill ? { invoke_skill: opts.invoke_skill } : {}),
        },
      });
      const request = queued ? { id: S.currentId, body: queued } : S.pendingTurn;
      // What this view holds, for a queued turn's reply to carry only the turn.
      const have = !queued || S.partialTranscript || request.id !== S.currentId ? "" :
        "&have=" + ((S.historyStart || 0) + S.messages.length) + "&base=" + S.serverRevision + "&after=" + encodeURIComponent(S.messages.at(-1)?.id || "");
      S.sendingThread = request.id;
      S.sendRaced = false;
      const data = await net.api("/chat/threads/" + request.id + (queued ? "/queue?pack=1" + have : "/turns?pack=1&tail=1" + (S.historyStart != null ? "&history=1" : "")), { method: "POST", body: JSON.stringify(request.body) });
      if (queued && !data.sent) {
        // Held there (a Stop elsewhere) or another item went first.
        if (data.held) queue.holdQueued(opts.queueId, origin);
        if (gen === S.generation) await sync.reconcileThread().catch(() => {});
        return false;
      }
      if (opts?.queueId) queue.acknowledgeQueuedTurn(origin, opts.queueId);
      // Accepted, so no longer unconfirmed, even if the user navigated away
      // meanwhile: cleared by its own thread id, not whichever chat is open.
      if (!queued) sync.setPendingTurn(null, request.id);
      if (gen !== S.generation) return;
      let clearComposer = ownsComposer || opts?.clearComposer;
      if (usedPending || (opts?.clearComposer && attachments.length)) {
        // Files pasted or dropped while this send was in flight stay queued.
        const sent = new Set(attachments);
        const remaining = opts?.clearComposer ? attachments.slice() : null;
        S.pendingAttachments = S.pendingAttachments.filter((att) => {
          if (!remaining) return !sent.has(att);
          const idx = remaining.findIndex((item) => sameAttachment(item, att));
          if (idx < 0) return true;
          remaining.splice(idx, 1);
          return false;
        });
        if (remaining?.length && S.pendingAttachments.length) clearComposer = false;
        if (S.pendingAttachments.length) S.draftFiles.set(S.currentId, S.pendingAttachments);
        else S.draftFiles.delete(S.currentId);
        composer.renderAttachList();
      }
      if (clearComposer && S.input.value === text) {
        if (window.FuseComposerSpell) FuseComposerSpell.learnFromSent(text);
        S.input.value = "";
        S.drafts.delete(S.currentId);
        if (window.FuseComposerSpell) {
          FuseComposerSpell.close();
          FuseComposerSpell.refresh();
        }
        composer.restoreEnterKeyHint();
        composer.resizeInput();
      }
      const thread = data.thread && withTranscript(net.unpackThread(data.thread));
      // History may have finished between the POST and its append receipt.
      let before = request.undoSnap || undoSnap;
      if (S.historyStart != null) {
        const [user, reply] = data.thread?.messages?.slice(-2) || [];
        before = data.inverse || (data.thread?.messages_from != null && reply && { cut: user.id, end: reply.id });
      } else if (!before && thread && !thread.partial && data.thread.messages_from != null) before = sidebar.snapshotMessages();
      // Kept through a full read, so the transcript does not shrink under it.
      if (thread) {
        pending.remove();
        sync.acceptThread(thread);
      } else {
        if (S.partialTranscript) S.historyTail.waiting = false;
        await sync.reconcileThread().catch(() => {});
      }
      // Run events that came before this reply come again from its cursor.
      if (S.sendRaced) { S.sendRaced = false; sync.replayGap(); }
      if (!thread?.partial && gen === S.generation) sidebar.rememberUndo(before);
      if (retrying && gen === S.generation && S.queuedTurns?.length) queue.loadQueue();
      // The acknowledgment is a consistent snapshot. If the socket already
      // applied later progress of this run, acceptThread keeps that reply.
      return true;
    } catch (error) {
      // Refused for good: no longer unconfirmed, even with another chat open now.
      if (!error.local && error.status && error.status < 500) {
        if (gen === S.generation && !S.currentId) S.pendingCreate = null;
        if (!opts?.queueBody) sync.setPendingTurn(null, S.sendingThread || origin);
      }
      if (gen !== S.generation) return false;
      window.fuseSound?.play("error");
      if ((opts?.undoSnap || opts?.truncatedTo != null) && !S.input.value.trim() && !S.pendingAttachments.length) {
        // The transcript was never truncated, so a failed replacement only
        // needs its text (and files) back in the composer to try again.
        S.input.value = text;
        S.drafts.set(originDraft, text);
        S.pendingAttachments = attachments;
        composer.renderAttachList();
        composer.resizeInput();
      }
      if (error.local) {
        sync.showFailure("Could not confirm the send; your draft is kept", error);
      } else if (error.status === 409) {
        await sync.reconcileThread().catch(() => {});
        sync.showFailure("Could not confirm the send; your draft is kept", error);
      } else if (error.status && error.status < 500) {
        sync.showFailure("Could not confirm the send; your draft is kept", error);
      } else {
        net.markDisconnected();
        sync.showFailure("Could not connect to the backend", error);
      }
      return false;
    } finally {
      pending.remove();
      S.pendingSend = null;
      S.root.classList.remove("is-composer-sent");
      ui.syncLiveDock();
      if (ownsComposer) S.input.readOnly = false;
      if (opts?.progress) picker.releaseHint("turn");
      // `sending` is global, not per thread: a navigation away mid-send must
      // still release it or every send/open/new-chat control stays locked.
      S.sending = false;
      S.sendingThread = "";
      // A send that failed or was held after its run's events went by reads the chat.
      if (S.sendRaced && gen === S.generation) sync.reconcileThread().catch(() => {});
      S.sendRaced = false;
      if (gen === S.generation) { transcript.setActive(S.messages.length > 0); composer.resizeInput(); }
      sync.syncStatus();
    }
  }

  return {
    closeRewind,
    completeTurn,
    openRewind,
    continueAssistant,
    retryAssistant,
    retryLastTurn,
    requestStop,
    send,
    stopActiveRun,
    LOCAL_SLASH,
  };
}

export { LOCAL_SLASH };
