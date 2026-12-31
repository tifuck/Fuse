// Thread navigation: open, list mutation, rename, session project.
import { S } from '../state.js';
import { acceptPool, refreshPool } from '../poolbadge.js';
import { draftKey, newSession, pickInitialModel, resolveListedModel } from '../state.js';
import { archiveMayHaveChanged, ensureArchive, sendThreadView } from '../sync/stream.js';
import { projectKey } from './projects.js';

function isUntitledThread(current) {
  if (!current) return true;
  const title = (current.title || "").trim();
  if (!title || title.toLowerCase() === "new chat") return true;
  if (current.kind === "project" && current.project_name &&
      title.toLowerCase() === String(current.project_name).trim().toLowerCase()) return true;
  return false;
}

// A snapshot message as the transcript holds it once a thread opens.
function openedMessage(msg) {
  return {
    id: msg.id,
    role: msg.role,
    content: msg.content || "",
    reasoning: msg.reasoning || "",
    error: msg.error || "",
    usage: msg.usage || null,
    model: msg.model || "",
    tools: Array.isArray(msg.tools) ? msg.tools : [],
    tools_live: Boolean(msg.tools_live),
    segments: Array.isArray(msg.segments) ? msg.segments : undefined,
    // Skill-proposal cards render from these; the reconcile after opening
    // reports "unchanged" and never brings them back.
    permissions: Array.isArray(msg.permissions) ? msg.permissions : [],
    notice: msg.notice || "",
    elapsedMs: msg.elapsedMs ?? null,
    endedAt: typeof msg.endedAt === "string" ? msg.endedAt : "",
    stopped: Boolean(msg.stopped),
    attachments: Array.isArray(msg.attachments) ? msg.attachments : [],
    auto: Boolean(msg.auto),
  };
}

// What a snapshot proves this thread can have. Permission asks only wait
// inside a run. A subagent leaves a spawn trace in the transcript and a
// command a command trace (the server deletes a child run whose trace is
// gone, chat_children.purge_orphan_subagents); live ones also set `running`.
// A subagent's own commands are not in this transcript: agents imply jobs.
function snapshotWork(data) {
  const live = data.running !== false || Boolean(data.run && ["queued", "running"].includes(data.run.status));
  const named = (pattern) => (data.messages || []).some((msg) => (msg.tools || []).some((trace) => trace && pattern.test(trace.name || "")));
  const agents = live || Boolean(data.history_start) || named(/subagent/);
  return { live, agents, jobs: agents || named(/command|monitor/) };
}

export function createThreads(ctx) {
  const { agents, artifacts, chatApi, composer, context, drawer, hostStats, net, overlays, panels, perms, picker, projects, render, secrets, spinners, sync, traces, transcript, turns, undo } = ctx;
    function upsertLocal(thread) {
    if (!thread?.id || (thread.kind && thread.kind !== "chat" && thread.kind !== "project")) return;
    const bucket = thread.archived ? S.archivedThreads : S.threads;
    const other = thread.archived ? S.threads : S.archivedThreads;
    const idx = bucket.findIndex((item) => item.id === thread.id);
    const prior = idx >= 0 ? bucket[idx] : other.find((item) => item.id === thread.id);
    // A row this page did not know, or one whose place in the archive moved,
    // can change the Archived counts.
    if (!prior || Boolean(prior.archived) !== Boolean(thread.archived) ||
        (thread.archived && (prior.kind === "project") !== (thread.kind === "project"))) archiveMayHaveChanged();
    // A reply can be older than what the socket already said (a rename built
    // as the turn started): its running flag only seeds a chat not yet named.
    if (!S.serverRunning.has(thread.id)) S.serverRunning.set(thread.id, Boolean(thread.running));
    const running = thread.id === S.currentId ? spinners.currentThreadBusy() : S.serverRunning.get(thread.id);
    const lite = {
      id: thread.id,
      revision: thread.revision,
      title: thread.title,
      model: thread.model,
      archived: thread.archived,
      created_at: thread.created_at,
      kind: thread.kind || "chat",
      host_id: thread.host_id ?? null,
      project_id: thread.project_id ?? null,
      host_alias: thread.host_alias || "",
      project_name: thread.project_name || "",
      project_color: thread.project_color ?? prior?.project_color ?? "",
      project_logo_url: thread.project_logo_url ?? prior?.project_logo_url ?? "",
      schedule_id: thread.schedule_id ?? prior?.schedule_id ?? null,
      updated_at: thread.updated_at,
      pinned: thread.pinned ?? prior?.pinned ?? false,
      pin_order: thread.pin_order ?? prior?.pin_order ?? 0,
      unread: thread.unread ?? prior?.unread ?? false,
      waiting: thread.waiting ?? prior?.waiting ?? false,
      running,
    };
    if (idx >= 0) bucket[idx] = lite;
    else bucket.unshift(lite);
    const drop = other.findIndex((item) => item.id === thread.id);
    if (drop >= 0) other.splice(drop, 1);
    bucket.sort((a, b) => String(b.updated_at).localeCompare(String(a.updated_at)));
    if (!thread.archived && thread.kind === "project" && thread.project_archived === false) {
      const project = projects.sidebarProject(thread.host_id, thread.project_id);
      if (project) project.archived = false;
    }
    if (!thread.archived && prior?.archived && thread.id === S.currentId) S.showArchived = false;
    syncThreadList(prior, lite);
  }

  // Follow the open chat once, whether a row update or a list replacement
  // first shows its promotion. Later updates leave the user's choices alone.
  function syncThreadList(prior, thread = threadById(S.currentId)) {
    if (prior?.kind === "chat" && thread?.kind === "project" && thread.id === S.currentId &&
        !thread.archived && !S.loading && !S.showArchived && !S.searchOpen && !S.historyQuery) {
      if (S.projectFilter && S.projectFilter !== projectKey(thread.host_id, thread.project_id)) {
        S.projectFilter = "";
        try { localStorage.setItem(S.STORE_PROJECT_FILTER, ""); } catch (_) {}
      }
      render.setHistoryTab("projects", { persist: true, silent: true });
    }
    syncTitle();
    render.renderHistory();
  }

    function dropThread(id) {
    if (id == null) return;
    if (!S.threads.some((item) => item.id === id)) archiveMayHaveChanged();
    S.pendingDeletes.delete(id);
    S.threads = S.threads.filter((item) => item.id !== id);
    S.archivedThreads = S.archivedThreads.filter((item) => item.id !== id);
    S.searchThreads = S.searchThreads.filter((item) => item.id !== id);
    S.searchArchived = S.searchArchived.filter((item) => item.id !== id);
    S.searchProjects = S.searchProjects.filter((item) => item.thread_id !== id);
  }

    function threadGone(id) {
    const known = S.threads.some((item) => item.id === id) || S.archivedThreads.some((item) => item.id === id);
    const ids = render.filteredHistory().map((item) => String(item.id));
    const at = ids.indexOf(String(id));
    const next = at < 0 ? "" : (ids[at + 1] ?? ids[at - 1] ?? "");
    undo.dropHistoryStacks(id);
    composer.forgetDraft(id);
    S.drafts.remote(id, "");
    S.draftFiles.delete(id);
    // A deleted/inaccessible thread resolves its unconfirmed send and its
    // queued messages outright: neither can ever be retried.
    if (S.pendingTurns.delete(String(id))) sync.setPendingTurn(S.pendingTurn);
    try {
      const gone = (key) => key === turns.queueStoreKey(id) || (key || "").startsWith(turns.queueStoreKey(id) + ".") ||
        key === turns.queueHoldKey(id) || (key || "").startsWith(turns.queueHoldKey(id) + ".");
      for (let i = localStorage.length - 1; i >= 0; i -= 1) {
        const key = localStorage.key(i);
        if (gone(key)) localStorage.removeItem(key);
      }
    } catch (_) {}
    dropThread(id);
    if (S.currentId !== id) { if (known) render.renderHistory(); return; }
    if (!known) return;
    if (next) openThread(next, { gone: true }).catch((error) => sync.showFailure("Could not open the chat", error));
    else chatApi.clearChatState({ keepList: true, gone: true });
  }

    function sessionProject() {
    if (S.pendingProject) return S.pendingProject;
    const current = threadById(S.currentId);
    if (current && current.kind === "project") {
      const info = projects.resolveProjectInfo(current.host_id, current.project_id);
      return {
        host_id: current.host_id,
        project_id: current.project_id,
        host_alias: info?.host_alias || current.host_alias || "",
        project_name: info?.project_name || current.project_name || "",
        remote_path: info?.remote_path || "",
        permission_mode: info?.permission_mode || "",
        color: info?.color || current.project_color || "",
        logo_url: info?.logo_url || current.project_logo_url || "",
      };
    }
    return null;
  }

    function syncTitle() {
    const current = threadById(S.currentId);
    const bound = sessionProject();
    const untitled = isUntitledThread(current);
    const name = untitled ? "" : current.title;
    // Called on every streamed frame: a write, even of the same text, makes
    // the page's :has() rules restyle the whole transcript.
    const setText = (el, text) => { if (el.textContent !== text) el.textContent = text; };
    const setAttr = (el, key, value) => { if (el.getAttribute(key) !== value) el.setAttribute(key, value); };
    if (S.titleEl) {
      setText(S.titleEl, name);
      S.titleEl.classList.toggle("is-untitled", untitled);
      // An untitled chat still has a heading for screen readers.
      S.titleEl.nextElementSibling?.toggleAttribute("hidden", Boolean(name));
    }
    S.root.classList.toggle("is-untitled", untitled);
    if (S.projectChip) {
      const project = bound && bound.project_name;
      if (bound && project) {
        if (S.projectChip.hidden) S.projectChip.hidden = false;
        if (S.projectName) setText(S.projectName, project);
        if (S.projectIconEl) {
          const icon = projects.projectIcon(bound, 14);
          if (S.projectIconEl._icon !== icon) S.projectIconEl.innerHTML = S.projectIconEl._icon = icon;
        }
        const title = [project, ...projects.projectWorkspaceDetails(bound)].join(" | ");
        setAttr(S.projectChip, "title", title);
        setAttr(S.projectChip, "aria-label", title);
      } else {
        if (!S.projectChip.hidden) S.projectChip.hidden = true;
        if (S.projectName) setText(S.projectName, "");
        S.projectChip.removeAttribute("title");
        S.projectChip.removeAttribute("aria-label");
      }
    }
    S.root.classList.toggle("is-project", Boolean(bound));
    hostStats.sync(bound);
    if (S.welcomeEl) {
      if (bound && (bound.project_name || bound.host_alias)) {
        const project = bound.project_name || "project";
        const alias = bound.host_alias || "machine";
        setText(S.welcomeEl, `Work on ${project} on ${alias}.`);
      } else {
        setText(S.welcomeEl, "What are we building?");
      }
    }
    const pageTitle = S.currentId && name && name !== "New chat" ? name + " - Fuse" : "Chat - Fuse";
    if (document.title !== pageTitle) document.title = pageTitle;
    composer.scheduleFitChatBar();
  }

    function pickerHostById(id) {
    return S.pickerHosts.find((host) => String(host.id) === String(id));
  }

    function bindCreatePayload(payload) {
    payload.bypass_permissions = Boolean(S.threadBypass);
    payload.auto_permissions = Boolean(S.threadAuto);
    if (S.threadMemoryOff) payload.memory_off = true;
    if (!S.pendingProject) return payload;
    payload.kind = "project";
    payload.host_id = S.pendingProject.host_id;
    payload.project_id = S.pendingProject.project_id;
    return payload;
  }

    async function startProjectThread(hostId, projectId, extra) {
    if (S.sending) return;
    const info = projects.resolveProjectInfo(hostId, projectId, extra);
    if (!info) {
      sync.showFailure("Could not start a project session", new Error("project not found"));
      return;
    }
    const nav = ++S.navigation;
    transcript.dismissRecaps(false);
    try {
      await sync.flushPending();
      if (nav !== S.navigation) return;
      render.setHistoryTab("projects", { persist: true, silent: true });
      chatApi.clearChatState();
      S.pendingProject = info;
      perms.applyNewChatMode();
      S.input.value = S.drafts.get(draftKey()) || "";
      S.pendingAttachments = S.draftFiles.get(draftKey()) || [];
      composer.renderAttachList();
      composer.resizeInput();
      // Choose a model first leaves a project's default unpicked too.
      const listed = resolveListedModel(info.default_model);
      if (listed && !S.pickModel) {
        S.modelId = listed;
        picker.renderPickerButton();
      }
      syncTitle();
      render.renderHistory();
    } catch (error) {
      // An open this superseded no longer ends its own loading state.
      if (nav === S.navigation) {
        S.loading = false;
        composer.syncComposer();
        if (!S.streaming) turns.drainQueue();
      }
      sync.showFailure("Could not start a project session", error);
    }
  }

    // The snapshot download of the navigation in progress; the next one ends it.
    let opening = null;

    function abortOpen() {
    if (opening) opening.abort();
    opening = null;
  }

    function markOpening(id, signal) {
    const panel = S.root.querySelector("[data-opening-chat]");
    if (!panel) return {};
    const row = S.historyList?.querySelector(`[data-thread="${CSS.escape(id)}"]`);
    row?.setAttribute("data-opening", "");
    const item = threadById(id);
    const timer = window.setTimeout(() => {
      panel.firstElementChild.textContent = item?.title ? "Opening " + item.title + "…" : "Opening chat…";
      panel.hidden = false;
    }, 450);
    const preview = ({ revision, text }) => {
      if (!signal.aborted && !item?.running && item?.revision === revision && id !== S.currentId) {
        panel.lastElementChild.textContent = text;
      }
    };
    const clear = () => {
      window.clearTimeout(timer);
      signal.removeEventListener("abort", clear);
      row?.removeAttribute("data-opening");
      panel.hidden = true;
      panel.lastElementChild.textContent = "";
    };
    signal.addEventListener("abort", clear, { once: true });
    return { clear, preview };
  }

  // Older pages only prepend. A competing snapshot or navigation always
  // wins; no page may change the socket cursor, settings, or the live tail.
  let paging;
  function olderPage() {
    const id = S.currentId, gen = S.generation, revision = S.serverRevision;
    const before = S.historyStart, anchor = S.messages[0]?.id;
    if (!before || !anchor || S.loading) return Promise.resolve(false);
    if (paging?.gen === gen && paging.before === before && paging.revision === revision) return paging.read;
    const current = () => id === S.currentId && gen === S.generation && !S.loading &&
      before === S.historyStart && anchor === S.messages[0]?.id && revision === S.serverRevision;
    const query = new URLSearchParams({ revision, before, anchor });
    const read = net.api(`/chat/threads/${id}/history?${query}`, { signal: S.generationSignal }).then(raw => {
      if (!current()) return false;
      const data = net.unpackThread(raw);
      const start = data.history_start;
      if (data.id !== id || data.revision !== revision || data.anchor !== anchor || data.before !== before ||
          !Number.isSafeInteger(start) || start < 0 || start >= before || data.messages?.length !== before - start) {
        throw new Error("Chat history did not match the open thread.");
      }
      S.historyStart = start;
      S.historyMedia = S.historyMedia.filter(item => item.index < start);
      S.messages = data.messages.map(openedMessage).concat(S.messages);
      transcript.paint();
      return true;
    }).catch(async error => {
      if (current()) {
        if (error.status === 409) await sync.reconcileThread().catch(sync.syncFailure);
        else sync.showFailure("Could not load older messages", error);
      }
      return false;
    }).finally(() => { if (paging?.read === read) paging = null; });
    paging = { gen, before, revision, read };
    return read;
  }

  // Explicit jumps and the rewind picker can need more than one page.
  async function loadHistoryUntil(found) {
    const gen = S.generation;
    while (gen === S.generation && S.historyStart && !found()) {
      if (!await olderPage()) return false;
    }
    return gen === S.generation;
  }

  function nearTop() {
    if (!S.historyStart || S.agentsOpen || S.thread.scrollTop > 500 || !S.thread.clientHeight ||
        (S.contextCut && S.messages.some(m => m.id === S.contextCut.id))) return;
    if (S.stickToBottom && S.thread.scrollHeight - S.thread.clientHeight > 500) return;
    olderPage().then(added => { if (added) requestAnimationFrame(nearTop); });
  }
  S.thread?.addEventListener?.("scroll", nearTop, { passive: true });
  S.thread?.addEventListener?.("wheel", event => { if (event.deltaY < 0 && !S.thread.scrollTop) nearTop(); }, { passive: true });

    async function openThread(id, opts) {
    const gone = Boolean(opts && opts.gone);
    if (S.sending && !gone) return;
    const nav = ++S.navigation;
    abortOpen();
    const abort = opening = new AbortController();
    const pending = markOpening(id, abort.signal);
    S.loading = true;
    composer.syncComposer();
    try {
    if (!gone) {
      // A deleted thread keeps nothing: no draft to stash and no save to wait for.
      S.drafts.set(draftKey(), S.input.value);
      await sync.flushPending();
    }
    if (nav !== S.navigation) return;
    const expectedGeneration = ++S.generation;
    const current = () => expectedGeneration === S.generation && nav === S.navigation;
    // The tail already names the revision a new turn must append to. Keep
    // the transcript read-only, but don't make Send wait for the prefix.
    let head = null;
    let workLeft = false;
    let data;
    try {
      data = await net.fetchThreadSnapshot(id, (partial) => {
        if (head || !current()) return;
        if (partial.id !== id || !Number.isSafeInteger(partial.event_cursor) || !Number.isSafeInteger(partial.revision) ||
            !Number.isSafeInteger(partial.message_count) || !partial.messages?.length || partial.message_count <= partial.messages.length) throw new Error("Invalid chat tail.");
        pending.clear?.();
        head = partial;
        workLeft = !snapshotWork(partial).agents;
        showOpenedThread(partial, gone);
        // Do not let a fresh append overtake a queue being restored.
        S.loading = Boolean(partial.queued_count || S.queuedTurns.length || S.pendingTurn?.body.replace_from != null);
        composer.syncComposer();
      }, abort.signal, pending.preview);
    } catch (error) {
      // A replaced navigation is not a chat that failed to open.
      if (abort.signal.aborted) return;
      if (head && current() && S.partialTranscript) sync.syncFailure(error);
      throw error;
    }
    if (!current()) return;
    pending.clear?.();
    if (opening === abort) opening = null;
    if (!head) showOpenedThread(data, gone);
    else {
      S.loading = false;
      // Never reapply the old run, settings, queue or cursors over a send
      // or socket event. Only the missing prefix belongs to this download.
      if (S.partialTranscript) {
        const tail = S.historyTail;
        if (data.id === head.id && data.revision === head.revision && data.event_cursor === head.event_cursor &&
            data.thread_cursor === head.thread_cursor && data.messages.length === head.message_count &&
            tail.waiting && tail.revision === S.serverRevision &&
            head.messages.every((msg, i) => msg.id === S.messages[i]?.id && msg.id === data.messages[tail.offset + i]?.id)) {
          S.messages = data.messages.slice(0, tail.offset).concat(S.messages);
          transcript.setPartialTranscript(false);
          undo.finishAppends();
          if (data.compaction?.meter && S.viewCursor === head.event_cursor) context.acceptMeter(data.compaction.meter);
          transcript.paint();
        } else {
          // A replacement snapshot, interrupted download or revision we
          // cannot account for: only a fresh full read can finish this view.
          tail.waiting = false;
          await sync.reconcileThread(true);
          if (!current()) return;
        }
      }
      if (workLeft) loadWork({ ...data, messages: S.messages, run: S.activeRun });
    }
    const meter = data.compaction?.meter;
    const listed = S.modelsById.get(meter?.model)?.contextWindow;
    if (data.meter_pending || (listed && listed !== meter.limit && !data.compaction.window_override)) refreshMeter(data);
    // A kept snapshot's meter is up to its TTL old, and the account it names
    // may have lost its pin since: read the account the next request uses.
    refreshPool(true);
    if (window.FuseComposerSpell) {
      // Learning from every earlier prompt is not needed for the first paint.
      const prompts = S.messages.filter((m) => m.role === "user" && !m.auto).map((m) => m.content);
      transcript.whenIdle(() => {
        if (!current()) return;
        FuseComposerSpell.rebuildLearned(prompts);
        FuseComposerSpell.refresh();
      });
    }
    composer.refreshProjectListing();
    // An archived chat: its row (title, menu) is in the archive list.
    // A project session's instructions are read through that row.
    if (!threadById(id)) ensureArchive().then(() => { if (current() && data.kind === "project") panels.refreshProjectAgents(); }).catch(() => {});
    // Covers events consumed while the navigation snapshot was in flight
    // (reconcileThread skips them while loading): none when the snapshot is
    // as new as everything this tab has consumed.
    S.loading = false;
    if (S.viewCursor < Math.max(S.cursor, S.replayedThrough)) sync.reconcileThread(true).catch(sync.syncFailure);
    } finally {
      if (!abort.signal.aborted && opening === abort) { pending.clear?.(); opening = null; }
      if (nav === S.navigation) {
        S.loading = false;
        if (S.partialTranscript && S.historyTail) S.historyTail.waiting = false;
        if (S.historyStart) requestAnimationFrame(nearTop);
        composer.syncComposer();
        if (!S.streaming) turns.drainQueue();
      }
    }
  }

  // A catalog refresh can change the limit without advancing the thread cursor.
  // Recheck the server's meter, not the picker's guess or a stale kept snapshot.
  let meterRead = 0;
  function refreshMeter(snapshot) {
    if (!S.currentId || (!snapshot && (S.loading || traces.runIsActive(S.activeRun)))) return;
    const id = S.currentId, gen = S.generation, nav = S.navigation;
    const revision = snapshot?.revision ?? S.serverRevision;
    const cursor = snapshot?.event_cursor ?? S.viewCursor;
    const model = S.requestedModel || S.modelId;
    const read = ++meterRead;
    const stillOpen = () => read === meterRead && gen === S.generation && nav === S.navigation &&
      S.currentId === id && S.serverRevision === revision && S.viewCursor === cursor &&
      (S.requestedModel || S.modelId) === model && !S.sending && !S.dirty;
    transcript.whenIdle(async () => {
      if (!stillOpen()) return;
      const details = await net.api(`/chat/threads/${encodeURIComponent(id)}?history=1&meter=only`,
        { signal: S.generationSignal }).catch(() => null);
      if (!stillOpen() || details?.id !== id || details.revision !== revision ||
          details.run_id !== (S.activeRun?.id ?? null)) return;
      if (details.context_cut && !S.contextCut) {
        S.contextCut = details.context_cut;
        transcript.paint();
      }
      context.acceptMeter(details.meter);
    });
  }

    // The thread's subagents and background commands, when the snapshot does
  // not prove it has none (refreshAgents reads the commands too).
  function loadWork(data) {
    const work = snapshotWork(data);
    if (work.agents) { agents.refreshAgents(); return; }
    // As an empty agents read would leave it: the row's spinner now follows
    // this view, not the list's last word.
    S.agentsLoadedFor = data.id;
    const row = threadById(data.id);
    if (row) row.running = spinners.currentThreadBusy();
    render.renderHistory();
    if (work.jobs) agents.refreshJobs();
  }

    function showOpenedThread(data, gone = false) {
    if (!Number.isSafeInteger(data.event_cursor)) throw new Error("Chat snapshot is missing event_cursor.");
    // Every article of another thread is about to be replaced. Hidden, it is
    // skipped by the layout reads below (queue, dock, composer) instead of
    // being laid out once more just before paint() drops it; paint's
    // setActive shows the log again in this same task, so nothing flashes.
    if (S.log._threadId !== data.id) S.log.hidden = true;
    transcript.setPartialTranscript(Boolean(data.partial));
    S.historyTail = data.partial ? { offset: data.message_count - data.messages.length, revision: data.revision, waiting: true, appends: [] } : null;
    if (!gone) {
      S.drafts.set(draftKey(), S.input.value);
      S.draftFiles.set(draftKey(), S.pendingAttachments);
    }
    // acceptPermThread keeps subagent asks (a parent snapshot cannot settle
    // them); another chat's must not stay answerable here.
    const switched = S.currentId !== data.id;
    if (switched) S.permCards.clear();
    const left = S.currentId;
    S.currentId = data.id;
    if (switched) spinners.releaseRow(left);
    S.sessionId = "thread-" + data.id;
    const listed = resolveListedModel(data.model);
    // Saved for the chat's own model: another model keeps its own effort.
    S.threadEffort = data.reasoning_effort && listed ? { model: listed, value: data.reasoning_effort } : null;
    // Choose a model first: a chat whose model is gone asks again instead of
    // keeping the last chat's.
    S.modelId = listed || (S.pickModel ? "" : pickInitialModel());
    // Before the picker draws the badge: a chat with no meter asks once.
    acceptPool(data.compaction?.pool);
    picker.renderPickerButton();
    S.contextCut = data.context_cut || null;
    S.threadAutoCompact = null;
    context.acceptAutoCompact(data.compaction);
    S.threadRecaps = transcript.visibleRecaps(data);
    S.historyStart = data.history_start ?? null;
    S.historyMedia = data.history_media || [];
    S.messages = (data.messages || []).map(openedMessage);
    S.serverRevision = data.revision;
    perms.acceptPermThread(data);
    S.viewCursor = Number(data.event_cursor || 0);
    S.threadWatermark = Number.isSafeInteger(data.thread_cursor) ? Number(data.thread_cursor) : S.viewCursor;
    S.activeRun = data.run;
    // With the cursor and run it names: a live reply's patches are resent from there.
    sendThreadView();
    // Restore any live permission asks (parent or subagent) the event stream
    // cannot replay after a reload — child asks never touch the transcript.
    if (snapshotWork(data).live) perms.seedPendingFromServer(S.currentId);
    // So is a turn waiting on the Protect secrets window; another chat's closes.
    secrets.acceptThread(data);
    // Never carry the previous thread's meter into this one.
    S.liveMeter = null;
    S.compacting = Boolean(data.compacting);
    S.contextWarned = false;
    S.contextAlertHidden = false;
    if (S.activeRun && S.stoppingRunId && S.activeRun.id === S.stoppingRunId) S.activeRun.cancel_requested = true;
    if (!traces.runIsActive(S.activeRun) && (!S.activeRun || !S.stoppingRunId || S.activeRun.id === S.stoppingRunId)) S.stoppingRunId = "";
    sync.setRunning(false);
    sync.healStuckRun(S.activeRun);
    context.acceptCacheProbe(data.compaction?.cache);
    if (data.compaction && data.compaction.meter) context.acceptMeter(data.compaction.meter);
    else context.syncContextMeter();
    S.threadContext = data.context || "";
    S.threadMemoryOff = Boolean(data.memory_off);
    S.searchOn = Array.isArray(data.tools) ? data.tools.includes("web_search") : true;
    S.codeMode = panels.codeModeOf(data.tools);
    S.acceptedQueueCommands = new Set(data.accepted_queue_ids || []);
    turns.loadQueue(data.queued_count);
    if (!S.streaming) turns.drainQueue();
    S.dirty = false;
    S.settingsDirty = false;
    S.transcriptDirty = false;
    S.pendingCreate = null;
    S.pendingProject = null;
    S.pendingSave = null;
    S.input.value = S.drafts.get(S.currentId) || "";
    S.pendingAttachments = S.draftFiles.get(S.currentId) || [];
    composer.renderAttachList();
    composer.resizeInput();
    panels.syncMemoryUi();
    if (data.kind === "project") panels.refreshProjectAgents(true);
    else panels.renderProjectAgents(null);
    undo.loadHistoryStacks();
    sync.setThreadUrl(S.currentId);
    if (data.kind === "project") render.setHistoryTab("projects", { persist: true, silent: true });
    else render.setHistoryTab("chats", { persist: true, silent: true });
    S.stickToBottom = true;
    if (S.searchOpen) {
      const top = S.root.querySelector("[data-history-top]");
      const row = S.root.querySelector("[data-history-row]");
      S.searchOpen = false;
      if (top) top.classList.remove("is-searching");
      if (row) row.hidden = true;
      if (S.searchToggle) S.searchToggle.setAttribute("aria-expanded", "false");
    }
    if (S.historyQuery) {
      S.historyQuery = "";
      if (S.historySearch) S.historySearch.value = "";
      render.resetSearchLists();
    }
    const openedEmpty = S.root.classList.contains("is-empty");
    // Before the paint, which is laid out beside the pane.
    if (switched) artifacts.followThread();
    // The old thread's agents would draw into this one's last reply line.
    S.agentsRows = [];
    transcript.paint();
    if (!openedEmpty && S.messages.length > 0) transcript.playTranscriptFx();
    render.renderHistory();
    drawer.setHistoryOpen(false);
    artifacts.rememberLatestArtifact();
    agents.resetAgents(false);
    // The newest messages alone cannot prove a thread has none: then the
    // complete snapshot decides (openThread).
    if (!data.partial || snapshotWork(data).agents) loadWork(data);
    if (window.matchMedia("(hover: hover) and (pointer: fine)").matches) S.input.focus();
    picker.defaultHint();
    sync.syncStatus();
  }

    function startRename(row, thread) {
    // A detached row never takes focus, so finish() would never run and
    // S.renaming would freeze the list.
    if (!row?.isConnected) return;
    // One edit at a time: the end of one still saving redraws every row.
    if (S.renaming) return;
    // Started from the header with the list closed (Desktop's title menu, a
    // phone): the list opens, and its row takes focus once it is drawn.
    const opening = !row.getClientRects().length;
    if (opening && S.historyMobile.matches) drawer.setHistoryOpen(true);
    else if (opening) drawer.setHistoryPeek(true);
    S.renaming = true;
    render.forgetRow(row);
    const inputEl = document.createElement("input");
    inputEl.className = "rename";
    inputEl.setAttribute("aria-label", "Rename chat");
    inputEl.value = thread.title || "";
    inputEl.maxLength = 80;
    row.innerHTML = "";
    row.appendChild(inputEl);
    const take = () => { inputEl.focus(); inputEl.select(); };
    take();
    if (opening) window.requestAnimationFrame(() => window.requestAnimationFrame(take));
    let finishing = false;
    // Blurred, a title that cannot be saved ends the edit: the list stays
    // frozen while renaming.
    const finish = async (save, blurred = false) => {
      if (finishing) return;
      finishing = true;
      const next = inputEl.value.trim();
      if (save && next && next !== thread.title) {
        try {
          if (!net.requireLive()) {
            finishing = false;
            if (blurred) {
              S.renaming = false;
              render.renderHistory();
            }
            return;
          }
          const latest = threadById(thread.id) || thread;
          S.renameSaving = net.api("/chat/threads/" + thread.id, {
            method: "PATCH",
            body: JSON.stringify({ title: next, expected_revision: latest.revision, command_id: newSession() }),
          });
          const updated = await S.renameSaving;
          if (thread.id === S.currentId) S.serverRevision = Math.max(S.serverRevision, updated.revision);
          upsertLocal(updated);
        } catch (error) {
          finishing = false;
          if (blurred) {
            sync.showFailure("Could not rename the chat", error);
            S.renaming = false;
            render.renderHistory();
            return;
          }
          sync.showFailure("Could not rename; the title is still editable", error);
          inputEl.focus();
          inputEl.select();
          return;
        } finally { S.renameSaving = null; }
      }
      S.renaming = false;
      render.renderHistory();
      sync.reconcileThread().catch(sync.syncFailure);
    };
    inputEl.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        finish(true);
      } else if (event.key === "Escape") {
        event.preventDefault();
        finish(false);
      }
    });
    inputEl.addEventListener("blur", () => finish(true, true));
  }

    function threadById(id) {
    return S.threads.concat(S.archivedThreads).find((item) => item.id === id);
  }

    // Pinned order as shown, saved in one call (the drag and the menu's Move
  // up/down both end here).
  function savePinOrder(ids) {
    ids.forEach((pid, index) => {
      const item = threadById(pid);
      if (item) item.pin_order = index;
    });
    render.renderHistory();
    return net.api("/chat/threads/pin-order", {
      method: "POST",
      body: JSON.stringify({ ids, command_id: newSession() }),
    })
      .then((data) => {
        (data.threads || []).forEach(upsertLocal);
        render.renderHistory();
      })
      .catch((error) => {
        sync.showFailure("Could not save pinned order", error);
        render.refreshThreads().catch(() => {});
      });
  }

  // Shared by the row menu and FuseChatActions (a theme's reply actions).
  async function togglePin(id) {
    if (!net.requireLive()) return;
    const latest = threadById(id);
    if (!latest) return;
    const updated = await net.api("/chat/threads/" + id, {
      method: "PATCH",
      body: JSON.stringify({
        pinned: !latest.pinned,
        expected_revision: latest.revision,
        command_id: newSession(),
      }),
    });
    if (id === S.currentId) S.serverRevision = Math.max(S.serverRevision, updated.revision);
    upsertLocal(updated);
    render.renderHistory();
  }

  async function forkThread(id) {
    if (!net.requireLive()) return;
    const nav = S.navigation;
    await sync.flushPending();
    if (nav !== S.navigation) return;
    const copy = await net.api("/chat/threads/" + id + "/fork", { method: "POST", body: JSON.stringify({ expected_revision: threadById(id)?.revision, command_id: newSession() }) });
    upsertLocal(copy);
    render.renderHistory();
    picker.setHint("Forked. The copy runs on its own: new chat, subagent and command ids.");
    if (nav === S.navigation) await openThread(copy.id);
  }

    function threadMenu(anchor, id, at) {
    const thread = threadById(id);
    if (!thread) return;
    if (!net.requireLive()) return;
    // The keyboard alternative to dragging a pinned row; offered where the drag is.
    const pinIds = [...S.historyList.querySelectorAll("[data-history-item][data-pinned]")].map((el) => el.getAttribute("data-thread")).filter(Boolean);
    const at_ = pinIds.indexOf(String(id));
    const canMove = thread.pinned && at_ >= 0 && !S.historyQuery.trim() && !S.showArchived && !(S.historyTab === "projects" && S.projectFilter);
    const move = (by) => () => {
      const ids = pinIds.slice();
      ids.splice(at_ + by, 0, ids.splice(at_, 1)[0]);
      return savePinOrder(ids);
    };
    const moves = [];
    if (canMove && at_ > 0) moves.push({ label: "Move up", run: move(-1) });
    if (canMove && at_ < pinIds.length - 1) moves.push({ label: "Move down", run: move(1) });
    const items = [
      {
        label: thread.pinned ? "Unpin chat" : "Pin chat",
        run: () => togglePin(id),
      },
      ...moves,
      {
        label: "Rename",
        // A list repaint while the menu was open replaced the row it opened on.
        run: () => startRename(S.historyList.querySelector(`[data-history-item][data-thread="${CSS.escape(String(id))}"]`), threadById(id) || thread),
      },
      {
        label: "Fork",
        run: () => forkThread(id),
      },
      {
        label: thread.archived ? "Unarchive" : "Archive",
        run: async () => {
          if (!net.requireLive()) return;
          const nav = S.navigation;
          await sync.flushPending();
          if (nav !== S.navigation) return;
          const latest = threadById(id) || thread;
          const updated = await net.api("/chat/threads/" + id, {
            method: "PATCH",
            body: JSON.stringify({
              archived: !latest.archived,
              expected_revision: latest.revision,
              command_id: newSession(),
            }),
          });
          if (id === S.currentId) S.serverRevision = Math.max(S.serverRevision, updated.revision);
          upsertLocal(updated);
          if (nav === S.navigation && S.currentId === id && updated.archived) chatApi.clearChatState({ keepList: true });
          render.renderHistory();
          // Restoring a session also restores its archived project.
          if (!updated.archived && updated.kind === "project") render.refreshThreads().catch(() => {});
        },
      },
      { label: thread.kind === "project" ? "Move to another project" : "Move to project", run: () => projects.moveToProject(id) },
      ...(thread.kind === "project" && thread.project_id != null
        ? [{ label: "Project settings", run: () => projects.editProject(thread.host_id, thread.project_id) }]
        : []),
      {
        label: "Delete",
        danger: true,
        run: async () => {
          if (!net.requireLive()) return;
          if (!(await undo.askConfirm("Delete this chat? This cannot be undone.", { confirmLabel: "Delete", danger: true }))) return;
          const nav = S.navigation;
          const latest = threadById(id) || thread;
          S.pendingDeletes.add(id);
          try {
            await net.api("/chat/threads/" + id, {
              method: "DELETE",
              body: JSON.stringify({ expected_revision: latest.revision, command_id: newSession() }),
            });
          } catch (error) {
            if (error.status === 404) {
              threadGone(id);
              return;
            }
            if (error.status === 409) {
              // Only a 404 means it is gone: a failed refetch or retry left
              // the chat on the server, so it must stay in the list.
              try {
                // The 409 names the current revision; reading the whole chat
                // for it is the fallback.
                const revision = Number.isSafeInteger(error.data?.revision) ? error.data.revision : (await net.api("/chat/threads/" + id + "?pack=1")).revision;
                await net.api("/chat/threads/" + id, {
                  method: "DELETE",
                  body: JSON.stringify({ expected_revision: revision, command_id: newSession() }),
                });
              } catch (retryError) {
                if (retryError.status === 404) {
                  threadGone(id);
                  return;
                }
                S.pendingDeletes.delete(id);
                throw retryError;
              }
            } else {
              S.pendingDeletes.delete(id);
              throw error;
            }
          }
          if (nav !== S.navigation) return;
          threadGone(id);
        },
      },
    ];
    overlays.showPop(anchor, items, at);
  }

  return {
    abortOpen,
    savePinOrder,
    bindCreatePayload,
    openThread,
    refreshMeter,
    loadHistoryUntil,
    pickerHostById,
    sessionProject,
    startProjectThread,
    syncThreadList,
    syncTitle,
    threadById,
    threadGone,
    threadMenu,
    togglePin,
    forkThread,
    upsertLocal,
    isUntitledThread,
  };
}

export { isUntitledThread, openedMessage, snapshotWork };
