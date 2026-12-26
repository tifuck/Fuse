// Startup sequence: viewport pinning, mobile home, initial thread/artifact
// open, and the view a reload comes back to.
import { S, draftKey, resolveListedModel } from './state.js';
import { dropBootThread } from './net.js';

const RESUME = "fuse.chat.resume.v1";

// What was on screen when this address was last left, if this load is a
// reload of it: the build watcher's (app.js buildWatch), the user's, the
// desktop shell's. Any other navigation starts fresh.
function takeResume() {
  try {
    const raw = sessionStorage.getItem(RESUME);
    sessionStorage.removeItem(RESUME);
    if (!raw || performance.getEntriesByType("navigation")[0]?.type !== "reload") return null;
    const saved = JSON.parse(raw);
    return saved && saved.url === location.pathname + location.search ? saved : null;
  } catch (_) {
    return null;
  }
}

export function createBoot(ctx) {
  const { agents, artifacts, composer, picker, sidebar, sync, terminal, transcript } = ctx;
    if (window.visualViewport) {
    window.visualViewport.addEventListener("resize", composer.pinVisualViewport);
    window.visualViewport.addEventListener("scroll", composer.pinVisualViewport);
  }

    window.addEventListener("resize", composer.pinVisualViewport);

    window.addEventListener("orientationchange", () => {
    composer.pinVisualViewport();
    window.setTimeout(composer.pinVisualViewport, 350);
  });

    const resume = takeResume();
    if (resume?.uid === S.config.uid && Array.isArray(resume?.refusedDrafts)) {
      composer.restoreRefusedDrafts(resume.refusedDrafts);
    }

    // Terminal sessions outlive the page: an open dock reopens on its tabs.
    if (resume?.terminal) terminal.resume(resume.terminal);

    // Opened disclosures, the sidebar and the draft text already survive a
    // reload (sessionStorage, localStorage, the server); this is the rest.
    window.addEventListener("pagehide", () => {
    const agent = S.agentsOpen ? S.agentViewId : "";
    const project = !S.currentId && S.pendingProject;
    const saved = {
      url: location.pathname + location.search,
      uid: S.config.uid,
      refusedDrafts: composer.refusedDrafts(),
      list: S.root.classList.contains("is-history"),
      project: project ? [project.host_id, project.project_id] : null,
      // Choose a model first: the unsent chat's pick.
      model: !S.currentId && S.pickModel ? S.modelId : "",
      // An open subagent takes the transcript's place: S.mainScroll is where
      // the reader was in it.
      view: agent ? null : transcript.captureThreadViewport(S.currentId),
      main: agent ? S.mainScroll : null,
      agent,
      agentTop: agent && !S.agentStick && S.agentLogEl ? S.agentLogEl.scrollTop : null,
      fold: S.agentsFold,
      artifact: (S.artifactOpen && S.currentArtifact?.identifier) || "",
      terminal: terminal.snapshot(),
      input: {
        key: draftKey(),
        text: S.input.value,
        range: [S.input.selectionStart, S.input.selectionEnd],
        focused: document.activeElement === S.input,
      },
    };
    try { sessionStorage.setItem(RESUME, JSON.stringify(saved)); } catch (_) {}
  });

    async function comeBack(saved) {
    if (saved.project && !S.currentId) {
      const [host, id] = saved.project;
      const project = S.projects.find((item) => Number(item.id) === Number(id));
      await sidebar.startProjectThread(project?.host_id ?? host, id);
    }
    const model = !S.currentId && S.pickModel && resolveListedModel(saved.model);
    if (model) {
      S.modelId = model;
      picker.renderPickerButton();
    }
    const { input, view } = saved;
    // Only the caret: the text is the synced draft's to bring back. The box
    // can hold text that is not a draft (an unconfirmed send's, which the
    // retry owns), and that must not be pasted back.
    if (input && input.focused && input.key === draftKey() && input.text === S.input.value) {
      S.input.focus({ preventScroll: true });
      S.input.setSelectionRange(...input.range);
    }
    if (view && view.threadId === S.currentId && !view.following) {
      // An unrendered shell is far shorter than its message: render the one
      // the reader was in before measuring from it.
      if (S.historyStart && view.anchorId) {
        await sidebar.loadHistoryUntil(() => S.messages.some(m => m.id === view.anchorId));
        if (view.threadId !== S.currentId) return;
      }
      const anchor = view.anchorId && [...S.log.children].find((el) => el.dataset.messageId === view.anchorId);
      if (anchor?.hasAttribute("data-deferred-message")) transcript.hydrateHistoricalMessage(anchor);
      transcript.pauseThreadFollow();
      window.fuseHold(() => transcript.restoreThreadViewport(view), () => view.threadId === S.currentId);
    }
    if (saved.fold != null && S.currentId) agents.setAgentsFold(saved.fold);
    if (saved.agent && S.currentId) {
      await agents.showAgent(saved.agent);
      if (S.agentViewId === saved.agent) {
        if (saved.main) S.mainScroll = saved.main;
        if (saved.agentTop != null) {
          S.agentStick = false;
          window.fuseHold(() => agents.restoreAgentScroll(false, saved.agentTop), () => S.agentViewId === saved.agent && !S.agentStick);
        }
      }
    }
    // Last: opening a thread or a project session closes the phone's list.
    if (saved.list && S.historyMobile.matches) sidebar.setHistoryOpen(true, { home: true });
  }

    // A phone opens on the chat list unless it links a chat; a reload opens on
    // whichever of the two it left.
    if (S.historyMobile.matches && (resume ? resume.list : !new URLSearchParams(window.location.search).get("t"))) {
    sidebar.setHistoryOpen(true, { home: true });
  }

    const initialNavigation = S.navigation;

    // The Tasks page's "Plan in chat" opens /chat?draft=TEXT: the text goes in the box once, and leaves the address.
    const draft = new URLSearchParams(window.location.search).get("draft");
    if (draft != null) {
      const url = new URL(window.location.href);
      url.searchParams.delete("draft");
      history.replaceState(history.state, "", url.pathname + url.search + url.hash);
    }
    const fillDraft = () => {
      if (!draft || !S.input || S.navigation !== initialNavigation || S.composerVersion > 0) return;
      if (!S.syncInitialized || S.input.value || S.pendingAttachments.length) {
        picker.setHint("Kept your draft. Start planning with an empty message box.", "warn");
        return;
      }
      S.input.value = draft;
      S.input.dispatchEvent(new Event("input", { bubbles: true }));
      S.input.focus();
      S.input.setSelectionRange(draft.length, draft.length);
    };

    let linked = null;

    const openLinked = () => linked || (linked = Promise.resolve().then(() => {
      // Somewhere else already: its snapshot, downloading since <head>, is not read.
      if (S.navigation !== initialNavigation) { dropBootThread(); return; }
      const params = new URLSearchParams(window.location.search);
      const wanted = (params.get("t") || "").trim();
      const art = resume ? resume.artifact : (params.get("a") || "").trim();
      const open = wanted ? sidebar.openThread(wanted) : Promise.resolve();
      return open.then(async () => {
        // The pane opens at once (its page loads after), so the reading
        // position below is measured against the final layout.
        const shown = art && artifacts.artifactsInThread().some((t) => t.identifier === art) ? artifacts.showArtifact(art) : null;
        if (!shown) artifacts.rememberLatestArtifact();
        // Not if the user already went somewhere else. A view that cannot be
        // restored is not a chat that failed to load.
        if (resume && (S.currentId || "") === wanted) await comeBack(resume).catch((error) => console.warn("Could not restore the view", error));
        const messageId = params.get("message");
        if (!resume && messageId && wanted && S.currentId === wanted) {
          if (S.historyStart) await sidebar.loadHistoryUntil(() => S.messages.some(m => m.id === messageId));
          if (S.currentId !== wanted) return;
          const row = transcript.revealMessage(messageId);
          if (row) {
            transcript.pauseThreadFollow();
            row.scrollIntoView({ block: "center" });
            row.classList.add("is-work-highlight");
            setTimeout(() => row.classList.remove("is-work-highlight"), 1800);
          }
        }
        return shown;
      });
    }));

    // The linked thread opens as soon as the history lists it (its snapshot
    // has been downloading since <head>), not after the socket. An archived
    // one is not in that list, and a sync that failed still opens it: both
    // wait for connectSync, as before.
    sync.connectSync(true, false, () => {
      if (sidebar.threadById((new URLSearchParams(window.location.search).get("t") || "").trim())) openLinked().catch(() => {});
    })
    .then(openLinked)
    .finally(fillDraft)
    .catch((error) => sync.showFailure("Could not load the chat history", error));

  return {

  };
}
