// Memory, skills, view menus, context tabs, lightbox.
import { S } from './state.js';
import { newSession } from './state.js';
import { modalInert, returnFocus } from './overlays.js';

let viewMenuState = false;

// The chat whose AGENTS.md body the tab holds: an opened chat reads only
// whether there is one (?meta=1); the Context sheet reads the body.
let agentsBodyFor = "";
// The newest read of it (or save): an older answer is not drawn.
let agentsRead = 0;

export function createPanels(ctx) {
  const { agents, artifacts, composer, net, overlays, perms, picker, sidebar, sync, transcript } = ctx;

  // A chat's code mode (chat_tools.code_setting): run_code alone, beside the
  // direct tools, or the direct tools alone. Stored with the chat's tools;
  // S.codeMode is "" while the chat follows the account default (S.codeDefault).
  const CODE_MODES = [
    { id: "only", label: "Code only", hint: "Every file and shell call goes through run_code, batched into fewer, faster steps. Best for most tasks." },
    { id: "mixed", label: "Code + tools", hint: "run_code and the regular file and shell tools. The agent is steered to run_code for most steps." },
    { id: "none", label: "Tools only", hint: "The regular file and shell tools, one call at a time, without run_code. Slower in large codebases." },
  ];
  const CODE_NOTE = "Applies from the next message, and to subagents started after the change.";
  // Why the chat does not get what the menu shows: run_code off on the server
  // (code_mode.available), or Code only not set up for this model (code_mode.code_only).
  const CODE_OFF = "run_code is not available on this server: the agent uses the regular file and shell tools.";
  const CODE_FALLBACK = "This model uses Code + tools: code-only is not set up for it.";
  let codeMenuEl = null;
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

    function enabledTools() {
    return [...(S.searchOn ? ["web_search"] : []), ...(S.codeMode ? ["code_" + S.codeMode] : [])];
  }

    // The chat's own code mode, or "" to follow the account default.
    function codeModeOf(tools) {
    return !Array.isArray(tools) ? "" : tools.includes("code_none") ? "none" : tools.includes("code_mixed") ? "mixed" : tools.includes("code_only") ? "only" : "";
  }

    function codeModeNow() {
    return S.codeMode || S.codeDefault;
  }

    function syncCodeChip() {
    const chip = S.codeChip;
    if (!chip) return;
    // Only a coding agent has run_code; where the server cannot run it, the menu says so.
    chip.hidden = !(S.config.coding || sidebar.sessionProject());
    const spec = CODE_MODES.find((m) => m.id === codeModeNow()) || CODE_MODES[0];
    chip.classList.toggle("is-on", spec.id !== "none");
    chip.classList.toggle("is-mixed", spec.id === "mixed");
    chip.classList.toggle("is-none", spec.id === "none");
    chip.setAttribute("aria-expanded", S.codeOpen ? "true" : "false");
    chip.setAttribute("aria-label", "Code mode: " + spec.label);
    chip.title = "Code mode: " + spec.label;
    const label = chip.querySelector("[data-code-chip-label]");
    if (label && label.textContent !== spec.label) label.textContent = spec.label;
  }

    // The code mode menu: the permission menu's mode control on its own.
    function renderCodeMenu() {
    if (!S.codeChip) return;
    if (codeMenuEl) codeMenuEl.remove();
    const menu = document.createElement("div");
    menu.className = "chat-perms-menu chat-code-menu" + (S.pickerSheetQuery.matches ? " is-sheet" : "");
    menu.setAttribute("role", "dialog");
    menu.setAttribute("aria-label", "Code mode");
    menu.tabIndex = -1;
    menu.hidden = true;
    menu.innerHTML =
      '<div class="chat-picker-head"><p>Code mode</p><button type="button" class="chat-menu-close" data-code-close aria-label="Close"><svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg></button></div>' +
      '<div class="chat-perms-foot"><div class="chat-perms-mode"><div class="chat-perms-modes" data-code-modes role="radiogroup" aria-label="Code mode" aria-describedby="chat-code-hint">' +
      CODE_MODES.map((m) => `<button type="button" role="radio" aria-checked="false" data-code-mode="${m.id}">${m.label}</button>`).join("") +
      '</div></div><p class="chat-perms-hint" id="chat-code-hint" data-code-hint></p>' +
      '<div class="chat-code-default"><span data-code-default-note></span><button type="button" data-code-default>Make default</button></div></div>';
    menu.addEventListener("click", (event) => event.stopPropagation());
    menu.querySelector("[data-code-close]").addEventListener("click", () => setCodeOpen(false));
    menu.querySelector("[data-code-default]").addEventListener("click", makeCodeDefault);
    menu.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      setCodeOpen(false);
      S.codeChip.focus();
    });
    const modes = menu.querySelector("[data-code-modes]");
    modes.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-code-mode]");
      if (btn) setCodeMode(btn.getAttribute("data-code-mode"));
    });
    // Radio pattern: arrows move to and pick the next mode.
    modes.addEventListener("keydown", (event) => {
      const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
      if (!step) return;
      event.preventDefault();
      const all = [...modes.querySelectorAll("[data-code-mode]")];
      const next = all[(all.indexOf(document.activeElement) + step + all.length) % all.length];
      next.focus();
      next.click();
    });
    overlays.attachSheetSwipe(menu, ".chat-picker-head", () => menu.classList.contains("is-sheet"), () => setCodeOpen(false));
    // Phones get the full-width sheet, portaled to the chat root (composer ancestors would contain it).
    if (S.pickerSheetQuery.matches) S.root.appendChild(menu);
    else S.codeChip.parentElement.appendChild(menu);
    codeMenuEl = menu;
    paintCodeMenu();
  }

    function paintCodeMenu() {
    if (!codeMenuEl) return;
    codeMenuEl.querySelectorAll("[data-code-mode]").forEach((btn) => {
      const on = btn.getAttribute("data-code-mode") === codeModeNow();
      btn.classList.toggle("is-on", on);
      btn.setAttribute("aria-checked", on ? "true" : "false");
      btn.tabIndex = on ? 0 : -1;
    });
    const spec = CODE_MODES.find((m) => m.id === codeModeNow()) || CODE_MODES[0];
    const model = S.modelsById.get(S.modelId);
    const fallback = spec.id === "only" && model && model.codeOnly === false ? CODE_FALLBACK + " " : "";
    codeMenuEl.querySelector("[data-code-hint]").textContent = !S.config.code_mode ? CODE_OFF
      : fallback + spec.hint + " " + CODE_NOTE;
    const isDefault = spec.id === S.codeDefault;
    const fallbackSpec = CODE_MODES.find((m) => m.id === S.codeDefault) || CODE_MODES[0];
    codeMenuEl.querySelector("[data-code-default-note]").textContent = isDefault
      ? "Your default for every chat and project." : "Default: " + fallbackSpec.label + ".";
    codeMenuEl.querySelector("[data-code-default]").hidden = isDefault;
  }

    function placeCodeMenu() {
    composer.placeComposerPop(codeMenuEl, S.codeChip, 30 * 16, true);
  }

    function setCodeOpen(open) {
    const next = Boolean(open);
    if (!S.codeChip || next === Boolean(S.codeOpen)) return;
    S.codeOpen = next;
    if (next) {
      picker.closePicker();
      perms.setPermsOpen(false);
      overlays.overlayPush("code");
      if (!codeMenuEl) renderCodeMenu();
      else codeMenuEl.classList.toggle("is-sheet", S.pickerSheetQuery.matches);
      codeMenuEl.hidden = false;
      paintCodeMenu();
      placeCodeMenu();
      (codeMenuEl.querySelector("[data-code-mode].is-on") || codeMenuEl).focus({ preventScroll: true });
    } else {
      overlays.armOverlayGhost(codeMenuEl?.querySelector("[data-code-close]"));
      overlays.overlayDrop("code");
      if (codeMenuEl) codeMenuEl.hidden = true;
      returnFocus(codeMenuEl, S.codeChip);
    }
    syncCodeChip();
  }

    // The phone sheet and the popover live in different parents: rebuild on a switch.
    function codeSheetChanged() {
    if (codeMenuEl) {
      codeMenuEl.remove();
      codeMenuEl = null;
    }
    if (!S.codeOpen) return;
    renderCodeMenu();
    codeMenuEl.hidden = false;
    placeCodeMenu();
  }

    function setCodeMode(mode) {
    if (!CODE_MODES.some((m) => m.id === mode)) return;
    if (mode === codeModeNow()) return;
    if (!net.requireLive()) return;
    // Picking the default makes the chat follow it again.
    S.codeMode = mode === S.codeDefault ? "" : mode;
    composer.persist();
    paintCodeMenu();
    syncCodeChip();
  }

    // This chat's mode becomes the account default: every chat and project
    // that has not picked its own follows it, this one included.
    async function makeCodeDefault(event) {
    const btn = event.currentTarget;
    const mode = codeModeNow();
    if (mode === S.codeDefault || !net.requireLive()) return;
    btn.disabled = true;
    try {
      sync.acceptContext(await net.api("/chat/context", { method: "PUT", body: JSON.stringify({
        code_mode: mode, expected_revision: S.contextRevision, command_id: newSession(),
      }) }));
      if (S.codeMode === S.codeDefault) {
        S.codeMode = "";
        composer.persist();
      }
    } catch (error) {
      sync.showFailure("Could not save the default code mode", error);
    } finally {
      btn.disabled = false;
      paintCodeMenu();
      syncCodeChip();
    }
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
    syncCodeChip();
    paintCodeMenu();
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
    const content = S.agentsBody.value;
    try {
      const data = await net.api("/chat/threads/" + id + "/project-agents", {
        method: "PUT",
        body: JSON.stringify({ content }),
      });
      if (id !== S.currentId) return;
      // Typed while it saved: still unsaved, and kept in the box.
      S.agentsDirty = S.agentsBody.value !== content;
      agentsRead += 1;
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
    const read = ++agentsRead;
    let data;
    try {
      // The body only for the open sheet; opening it reads again.
      data = await net.api("/chat/threads/" + id + "/project-agents" + (S.memoryOpen ? "" : "?meta=1"));
    } catch {
      data = { applicable: true, state: "error", reason: "" };
    }
    // Another chat opened meanwhile renders its own state.
    if (id === S.currentId && read === agentsRead) renderProjectAgents(data);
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
    if (S.contextSaving) { await S.contextSaving.catch(() => {}); return saveMemory(); }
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
      // Another chat opened while this waited: S.serverRevision is that
      // chat's, this one's is on its list row.
      const row = id === S.currentId ? null : S.threads.concat(S.archivedThreads).find((item) => item.id === id);
      if (id !== S.currentId && !row) throw new Error("The chat closed before its memory setting was saved.");
      const data = await net.api(`/chat/threads/${encodeURIComponent(id)}`, {
        method: "PATCH",
        body: JSON.stringify({ memory_off: off, expected_revision: row ? row.revision : S.serverRevision }),
      });
      if (data && data.revision != null) {
        if (id === S.currentId) S.serverRevision = data.revision;
        else if (row) row.revision = data.revision;
      }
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
    codeModeOf,
    codeSheetChanged,
    enabledTools,
    placeCodeMenu,
    setCodeOpen,
    get codeMenuEl() { return codeMenuEl; },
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
