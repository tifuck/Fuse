// Memory, skills, view menus, context tabs, lightbox.
import { S } from './state.js';
import { newSession } from './state.js';
import { modalInert, returnFocus } from './overlays.js';

let viewMenuState = false;

// The chat whose AGENTS.md body the tab holds: an opened chat reads only
// whether there is one (?meta=1); the Context sheet reads the body.
let agentsBodyFor = "";

export function createPanels(ctx) {
  const { agents, artifacts, composer, net, overlays, perms, picker, sidebar, sync, transcript } = ctx;
    function setContextTab(name) {
    S.contextTab = S.contextTabButtons.some((btn) => btn.getAttribute("data-context-tab") === name) ? name : "instructions";
    S.contextTabButtons.forEach((btn) => {
      const on = btn.getAttribute("data-context-tab") === S.contextTab;
      btn.classList.toggle("is-on", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
      const panel = S.root.querySelector('[data-context-panel="' + btn.getAttribute("data-context-tab") + '"]');
      if (panel) panel.hidden = !on;
    });
  }

    // Code mode is on unless the chat lists code_off (chat_tools.CODE_OFF).
    function enabledTools() {
    return [...(S.searchOn ? ["web_search"] : []), ...(S.codeOn ? [] : ["code_off"])];
  }

    function hasMemory() {
    const fallback = ((S.config.context && S.config.context.default_instructions) || "").trim();
    const instr = (S.instructions || "").trim();
    const customInstr = Boolean(instr && instr !== fallback);
    return Boolean(customInstr || (S.profile || "").trim() || (S.threadContext || "").trim());
  }

    function syncMemoryUi() {
    if (S.memoryInstructions) S.memoryInstructions.value = S.instructions;
    if (S.memoryProfile) S.memoryProfile.value = S.profile;
    if (S.memoryThread) S.memoryThread.value = S.threadContext;
    if (S.chatMemoryToggle) {
      S.chatMemoryToggle.checked = S.memoryEnabled && !S.threadMemoryOff;
      S.chatMemoryToggle.disabled = !S.memoryEnabled;
      S.chatMemoryNote.textContent = S.memoryEnabled
        ? "Saves and recalls notes across chats. Changes apply from the next message."
        : "Off for your account. Turn it on in Settings › Chat defaults.";
    }
    if (S.memoryPanel) S.memoryPanel.hidden = !S.memoryOpen;
    if (S.memoryBackdrop) S.memoryBackdrop.hidden = !S.memoryOpen;
    S.root.classList.toggle("is-memory", S.memoryOpen);
    if (S.memoryToggle) {
      S.memoryToggle.setAttribute("aria-expanded", S.memoryOpen ? "true" : "false");
      S.memoryToggle.classList.toggle("is-on", S.memoryOpen);
      S.memoryToggle.classList.toggle("has-notes", !S.memoryOpen && (hasMemory() || S.projectAgentsOk));
    }
    if (S.searchChip) {
      const ready = S.config.web !== false;
      S.searchChip.classList.toggle("is-on", S.searchOn && ready);
      S.searchChip.setAttribute("aria-pressed", S.searchOn && ready ? "true" : "false");
      S.searchChip.title = !ready ? "Web search is off: pick a machine for it in Settings › Web search"
        : S.searchOn ? "Web search is on" : "Web search is off";
    }
    if (S.codeChip) {
      // Only a coding agent has run_code, and only where the server can run it.
      S.codeChip.hidden = !(S.config.code_mode && (S.config.coding || sidebar.sessionProject()));
      S.codeChip.classList.toggle("is-on", S.codeOn);
      S.codeChip.setAttribute("aria-pressed", S.codeOn ? "true" : "false");
      S.codeChip.title = S.codeOn ? "Code mode is on: the agent works through run_code only"
        : "Code mode is off: the agent may also call its tools directly, beside run_code";
    }
  }

    // The AGENTS.md tab: shown for a reachable project, edits kept until
  // saved or another chat opens.
    function renderAgentsTab(data) {
    if (!S.agentsTab) return;
    const editable = Boolean(data && data.applicable && (data.state === "loaded" || data.state === "missing"));
    if (S.agentsFor !== S.currentId) {
      S.agentsDirty = false;
      agentsBodyFor = "";
    }
    S.agentsFor = S.currentId;
    S.agentsTab.hidden = !editable;
    if (!editable) {
      if (S.contextTab === "agents") setContextTab("instructions");
      return;
    }
    S.agentsTab.textContent = data.name || "AGENTS.md";
    if (typeof data.body === "string") {
      if (!S.agentsDirty) S.agentsBody.value = data.body;
      agentsBodyFor = S.currentId;
    } else if (agentsBodyFor !== S.currentId) S.agentsBody.value = "";
    // Nothing to edit, or save over the file, until its body is here.
    const locked = Boolean(data.truncated) || agentsBodyFor !== S.currentId;
    S.agentsBody.readOnly = locked;
    S.agentsSave.disabled = locked;
    S.agentsStatus.textContent = data.truncated ? "Too long to edit here; open the file on the machine." : "";
    S.agentsStatus.classList.remove("is-ok");
  }

    async function saveProjectAgents() {
    const id = S.currentId;
    if (!id || !S.agentsBody || !net.requireLive()) return;
    S.agentsSave.disabled = true;
    S.agentsStatus.textContent = "Saving…";
    S.agentsStatus.classList.remove("is-ok");
    try {
      const data = await net.api("/chat/threads/" + id + "/project-agents", {
        method: "PUT",
        body: JSON.stringify({ content: S.agentsBody.value }),
      });
      if (id !== S.currentId) return;
      S.agentsDirty = false;
      renderProjectAgents(data);
      S.agentsStatus.textContent = "Saved. Applies from the next message.";
      S.agentsStatus.classList.add("is-ok");
    } catch (error) {
      if (id === S.currentId) S.agentsStatus.textContent = "Not saved: " + ((error && error.message) || "error");
    } finally {
      if (id === S.currentId) S.agentsSave.disabled = S.agentsBody.readOnly;
    }
  }

    function renderProjectAgents(data) {
    S.projectAgentsOk = Boolean(data && data.applicable && data.state === "loaded");
    renderAgentsTab(data);
    if (!S.memoryProject) {
      syncMemoryUi();
      return;
    }
    if (!data || !data.applicable) {
      S.memoryProject.hidden = true;
      syncMemoryUi();
      return;
    }
    let label;
    if (data.state === "loaded") {
      label = "Project instructions: " + (data.name || "AGENTS.md") + " loaded from the project folder.";
    } else if (data.state === "missing") {
      label = "No AGENTS.md, agent.md, or CLAUDE.md found in the project folder.";
    } else if (data.reason === "locked") {
      label = "Project instructions unavailable: machines are locked.";
    } else {
      label = "Project instructions unavailable: machine not reachable.";
    }
    S.memoryProject.textContent = label;
    S.memoryProject.classList.toggle("is-ok", data.state === "loaded");
    S.memoryProject.hidden = false;
    syncMemoryUi();
  }

    async function refreshProjectAgents() {
    const id = S.currentId;
    if (!id) {
      renderProjectAgents(null);
      return;
    }
    const thread = sidebar.threadById(id);
    if (!thread || thread.kind !== "project") {
      renderProjectAgents(null);
      return;
    }
    let data;
    try {
      // The body only for the open sheet; opening it reads again.
      data = await net.api("/chat/threads/" + id + "/project-agents" + (S.memoryOpen ? "" : "?meta=1"));
    } catch {
      data = { applicable: true, state: "error", reason: "" };
    }
    // Another chat opened meanwhile renders its own state.
    if (id === S.currentId) renderProjectAgents(data);
  }

    function queueMemorySave() {
    S.memoryDirty = true;
    S.contextEdit += 1;
    sync.syncStatus();
    window.clearTimeout(S.memoryTimer);
    S.memoryTimer = window.setTimeout(() => {
      saveMemory().catch((error) => sync.showFailure("Could not save the context", error));
    }, 400);
  }

    async function saveMemory() {
    window.clearTimeout(S.memoryTimer);
    if (S.contextSaving) { await S.contextSaving; return saveMemory(); }
    if (!S.memoryDirty) return;
    if (!net.isLive()) {
      net.markDisconnected();
      return;
    }
    const edit = S.contextEdit;
    if (!S.pendingContext || S.pendingContext.revision !== S.contextRevision) {
      S.pendingContext = { revision: S.contextRevision, command_id: newSession() };
    }
    S.contextSaving = net.api("/chat/context", {
      method: "PUT",
      body: JSON.stringify({
        instructions: S.instructions,
        profile: S.profile,
        expected_revision: S.contextRevision,
        command_id: S.pendingContext.command_id,
      }),
    });
    try {
      const data = await S.contextSaving;
      S.contextRevision = data.revision;
      S.pendingContext = null;
      if (edit === S.contextEdit) {
        S.memoryDirty = false;
        S.instructions = data.instructions;
        S.profile = data.profile;
        syncMemoryUi();
      }
      sync.syncStatus();
    } catch (error) {
      if (error.status === 409) {
        S.pendingContext = null;
        S.memoryDirty = false;
        try {
          sync.acceptContext(await net.api("/chat/context"));
        } catch (_) {
          // The edit lost the conflict and the winner could not be shown: say so.
          throw error;
        }
        return;
      }
      if (net.isTransportError(error)) net.markDisconnected();
      sync.syncStatus();
      throw error;
    } finally { S.contextSaving = null; }
  }

    // This chat's memory switch: saved like the permission mode, one write
    // at a time behind any chat save. An unsent chat sends it on create.
    async function setThreadMemory(on) {
    const off = !on;
    S.threadMemoryOff = off;
    syncMemoryUi();
    const id = S.currentId;
    if (!id) return;
    const task = S.saveChain.then(async () => {
      const data = await net.api(`/chat/threads/${encodeURIComponent(id)}`, {
        method: "PATCH",
        body: JSON.stringify({ memory_off: off, expected_revision: S.serverRevision }),
      });
      if (id === S.currentId && data && data.revision != null) S.serverRevision = data.revision;
      return data;
    });
    S.saveChain = task.catch(() => {});
    try {
      const data = await task;
      if (id === S.currentId && data) S.threadMemoryOff = Boolean(data.memory_off);
    } catch (error) {
      if (id === S.currentId) S.threadMemoryOff = !off;
      sync.showFailure("Could not change memory for this chat", error);
    }
    syncMemoryUi();
  }

    function openLightbox(src, name) {
    if (!src) return;
    closeLightbox();
    const overlay = document.createElement("div");
    overlay.className = "chat-lightbox";
    overlay.setAttribute("role", "dialog");
    overlay.setAttribute("aria-modal", "true");
    overlay.setAttribute("aria-label", name ? `Image preview: ${name}` : "Image preview");
    const img = document.createElement("img");
    img.className = "chat-lightbox-img";
    img.src = src;
    img.alt = name || "Image preview";
    overlay.appendChild(img);
    if (name) {
      const cap = document.createElement("p");
      cap.className = "chat-lightbox-name";
      cap.textContent = name;
      overlay.appendChild(cap);
    }
    const close = document.createElement("button");
    close.type = "button";
    close.className = "chat-lightbox-close";
    close.setAttribute("aria-label", "Close preview");
    close.innerHTML = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';
    overlay.appendChild(close);
    const onKey = (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        closeLightbox();
      }
    };
    close.addEventListener("click", () => closeLightbox());
    overlay.addEventListener("click", (event) => {
      if (event.target === overlay) closeLightbox();
    });
    document.body.appendChild(overlay);
    document.addEventListener("keydown", onKey);
    S.lightbox = { el: overlay, onKey, prevFocus: document.activeElement };
    modalInert(overlay, true);
    overlays.overlayPush("lightbox");
    requestAnimationFrame(() => {
      overlay.classList.add("is-open");
      close.focus();
    });
  }

    function closeLightbox() {
    if (!S.lightbox) return;
    const entry = S.lightbox;
    S.lightbox = null;
    overlays.overlayDrop("lightbox");
    document.removeEventListener("keydown", entry.onKey);
    entry.el.remove();
    modalInert(entry.el, false);
    if (entry.prevFocus && typeof entry.prevFocus.focus === "function") {
      try { entry.prevFocus.focus(); } catch (_) {}
    }
  }

    function syncSkillsUi() {
    if (S.skillsPanel) S.skillsPanel.hidden = !S.skillsOpen;
    if (S.skillsBackdrop) S.skillsBackdrop.hidden = !S.skillsOpen;
    S.root.classList.toggle("is-skills", S.skillsOpen);
    if (S.skillsToggle) {
      S.skillsToggle.setAttribute("aria-expanded", S.skillsOpen ? "true" : "false");
      S.skillsToggle.classList.toggle("is-on", S.skillsOpen);
    }
  }

    function setSkillsOpen(open) {
    const next = Boolean(open);
    if (next === S.skillsOpen) {
      if (next) syncSkillsUi();
      return;
    }
    S.skillsOpen = next;
    if (S.skillsOpen) {
      if (S.memoryOpen) setMemoryOpen(false);
      if (S.artifactOpen) artifacts.setArtifactOpen(false);
      perms.setPermsOpen(false);
      if (overlays.overlayIsMobile()) sidebar.setHistoryOpen(false);
      picker.closePicker();
      overlays.overlayPush("skills");
      if (document.activeElement === S.input) S.input.blur();
    } else {
      overlays.armOverlayGhost(S.skillsClose);
      overlays.overlayDrop("skills");
    }
    syncSkillsUi();
    modalInert(S.skillsPanel, S.skillsOpen);
    if (S.skillsOpen) S.skillsClose?.focus({ preventScroll: true });
    else returnFocus(S.skillsPanel, S.skillsToggle);
  }

    function setShowThinking(on) {
    S.showThinking = Boolean(on);
    try { localStorage.setItem(S.STORE_THINKING, S.showThinking ? "shown" : "hidden"); } catch (_) {}
    const toggle = S.viewMenu && S.viewMenu.querySelector("[data-thinking-toggle]");
    if (toggle) toggle.checked = S.showThinking;
    if (S.messages.length) transcript.paint();
    if (S.agentViewId && S.agentRun) agents.renderAgentView();
  }

    function closeViewMenuDom() {
    const wasOpen = S.viewMenu && !S.viewMenu.hidden;
    S.viewMenu.hidden = true;
    if (S.viewBackdrop) S.viewBackdrop.hidden = true;
    S.viewToggle.setAttribute("aria-expanded", "false");
    S.root.classList.remove("view-sheet-open");
    S.viewMenu.classList.remove("is-dragging");
    S.viewMenu.style.transform = "";
    viewMenuState = false;
    if (wasOpen) {
      overlays.armOverlayGhost(S.viewMenu.querySelector("[data-view-close]"));
      modalInert(S.viewMenu, false);
      returnFocus(S.viewMenu, S.viewToggle);
    }
  }

    function setViewMenuOpen(open) {
    if (!S.viewMenu || !S.viewToggle) return;
    const mobile = overlays.overlayIsMobile();
    const wasOpen = !S.viewMenu.hidden;
    if (!wasOpen && !open) return;
    S.viewMenu.classList.toggle("is-sheet-motion", mobile);
    S.viewMenu.hidden = !open;
    if (S.viewBackdrop) S.viewBackdrop.hidden = !open;
    S.viewToggle.setAttribute("aria-expanded", open ? "true" : "false");
    S.root.classList.toggle("view-sheet-open", open);
    modalInert(S.viewMenu, open);
    if (open) {
      overlays.overlayPush("view");
      viewMenuState = mobile;
      // A phone gets the sheet itself (tabindex=-1) so no keyboard pops.
      (mobile ? S.viewMenu : S.viewMenu.querySelector("button.is-on") || S.viewMenu.querySelector("[data-view]") || S.viewMenu).focus();
      window.FuseChatAppearance?.syncUi();
      return;
    }
    overlays.armOverlayGhost(S.viewMenu.querySelector("[data-view-close]"));
    overlays.overlayDrop("view");
    viewMenuState = false;
    S.viewMenu.classList.remove("is-dragging");
    S.viewMenu.style.transform = "";
    returnFocus(S.viewMenu, S.viewToggle);
  }

    function setMemoryOpen(open) {
    const next = Boolean(open);
    if (next === S.memoryOpen) {
      if (next) syncMemoryUi();
      return;
    }
    S.memoryOpen = next;
    if (open) {
      if (overlays.overlayIsMobile()) sidebar.setHistoryOpen(false);
      if (S.artifactOpen) artifacts.setArtifactOpen(false);
      if (S.skillsOpen) setSkillsOpen(false);
      picker.closePicker();
      overlays.overlayPush("memory");
      if (document.activeElement === S.input) S.input.blur();
      refreshProjectAgents();
    } else {
      overlays.armOverlayGhost(S.memoryClose);
      overlays.overlayDrop("memory");
    }
    syncMemoryUi();
    modalInert(S.memoryPanel, open);
    if (open) {
      const panel = S.root.querySelector('[data-context-panel="' + S.contextTab + '"]');
      const area = (panel && panel.querySelector("textarea")) || S.memoryInstructions;
      if (area) area.focus({ preventScroll: true });
    } else {
      returnFocus(S.memoryPanel, S.memoryToggle);
      composer.pinVisualViewport();
    }
  }

  return {
    closeLightbox,
    closeViewMenuDom,
    enabledTools,
    openLightbox,
    queueMemorySave,
    refreshProjectAgents,
    renderProjectAgents,
    saveProjectAgents,
    saveMemory,
    setContextTab,
    setMemoryOpen,
    setShowThinking,
    setSkillsOpen,
    setThreadMemory,
    setViewMenuOpen,
    syncMemoryUi,
  };
}
