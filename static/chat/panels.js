// Memory, skills, view menus, context tabs, lightbox.
import { S } from './state.js';
import { newSession } from './state.js';
import { modalInert, returnFocus } from './overlays.js';

let viewMenuState = false;

let memoryToggleSeq = 0;

export function createPanels(ctx) {
  const { agents, artifacts, composer, net, overlays, perms, picker, sidebar, sync, transcript } = ctx;

  // A chat's code mode (chat_tools.code_setting) is stored with the chat's tools;
  // S.codeMode is "" while the chat follows the account default (S.codeDefault).
  const CODE_MODES = [
    { id: "only", label: "Code only", desc: "Use run_code except for direct file writes and edits." },
    { id: "mixed", label: "Code + tools", desc: "Use run_code or call tools directly." },
    { id: "none", label: "Tools only", desc: "Direct tools only, one call at a time." },
  ];
  const CODE_NOTE = "Applies from the next message and to new subagents.";
  // Why the chat does not get what the menu shows: run_code off on the server
  // (code_mode.available), or Code only not set up for this model (code_mode.code_only).
  const CODE_OFF = "run_code is not available on this server: the agent uses the direct file and shell tools.";
  const CODE_FALLBACK = "This model runs Code only as Code + tools.";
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

    // The code mode menu: the three modes as a radio list, each with one line on what it does.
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
      '<div class="chat-mode-list" data-code-modes role="radiogroup" aria-label="Code mode" aria-describedby="chat-code-hint">' +
      CODE_MODES.map((m) => `<button type="button" class="chat-mode-opt" role="radio" aria-checked="false" data-code-mode="${m.id}">` +
        '<span class="chat-mode-mark" aria-hidden="true"></span>' +
        `<span class="chat-mode-name">${m.label}<span class="chat-mode-tag" data-code-default-tag hidden>Default</span></span>` +
        `<span class="chat-mode-desc">${m.desc}</span></button>`).join("") +
      '</div><div class="chat-perms-foot chat-mode-foot"><p class="chat-perms-hint" id="chat-code-hint" data-code-hint></p>' +
      '<button type="button" class="chat-mode-default" data-code-default>Make default</button></div>';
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
    const now = codeModeNow();
    codeMenuEl.querySelectorAll("[data-code-mode]").forEach((btn) => {
      const id = btn.getAttribute("data-code-mode");
      const on = id === now;
      btn.classList.toggle("is-on", on);
      btn.setAttribute("aria-checked", on ? "true" : "false");
      btn.tabIndex = on ? 0 : -1;
      btn.querySelector("[data-code-default-tag]").hidden = id !== S.codeDefault;
    });
    const model = S.modelsById.get(S.modelId);
    const fallback = now === "only" && model && model.codeOnly === false ? CODE_FALLBACK + " " : "";
    codeMenuEl.querySelector("[data-code-hint]").textContent = !S.config.code_mode ? CODE_OFF : fallback + CODE_NOTE;
    codeMenuEl.querySelector("[data-code-default]").hidden = now === S.codeDefault;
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
    for (const [el, next] of [
      [S.memoryInstructions, S.instructions || ""],
      [S.memoryProfile, S.profile || ""],
      [S.memoryThread, S.threadContext || ""],
    ]) {
      if (el && el.value !== next) el.value = next;
    }
    if (S.chatMemoryToggle) {
      const available = S.memoryAvailable !== false;
      const enabled = available && S.memoryEnabled;
      S.chatMemoryToggle.checked = enabled && !S.threadMemoryOff;
      S.chatMemoryToggle.disabled = !enabled;
      if (!available) {
        S.chatMemoryNote.textContent = "Disabled on this server.";
      } else if (!S.memoryEnabled) {
        S.chatMemoryNote.textContent = "Off for your account. Turn it on in Settings › Memory.";
      } else if (S.memoryMode === "read") {
        S.chatMemoryNote.textContent = "Recall only for this chat. Applies from the next message.";
      } else {
        S.chatMemoryNote.textContent = "Recalls notes and asks before saving. Applies from the next message.";
      }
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

  // A chat can move while the sheet is open. Drafts belong to a file, not
  // just the chat; returning to its folder restores the unsaved edit.
  const agentsDrafts = new Map();
  let agentsRead = 0;
  let agentsFor = "";
  let agentsFile = null;
  const savingFiles = new Set();

  function projectKey() {
    const project = sidebar.sessionProject();
    return JSON.stringify([S.currentId, project?.host_id, project?.project_id, project?.remote_path]);
  }

  function syncProjectAgents() {
    if (agentsFor !== projectKey()) return refreshProjectAgents();
  }

  function editProjectAgents() {
    if (agentsFile) agentsDrafts.set(agentsFile.key, { content: S.agentsBody.value, version: agentsFile.version });
  }

  function renderAgentsTab(data) {
    if (!S.agentsTab) return;
    const binding = data?.binding;
    const name = data?.name || "AGENTS.md";
    const key = JSON.stringify([binding, name]);
    const editable = Boolean(binding && data?.applicable && (data.state === "loaded" || data.state === "missing"));
    if (!editable || agentsFile?.key !== key || agentsFile.id !== S.currentId) {
      if (agentsFile && agentsDrafts.has(agentsFile.key) && agentsFile.id === S.currentId) {
        picker.setHint("Unsaved instructions stayed with the previous file.", "warn");
      }
      agentsFile = null;
      S.agentsBody.value = "";
    }
    S.agentsTab.hidden = !editable;
    if (editable && typeof data.body === "string") {
      agentsFile ||= { id: S.currentId, binding, key };
      const draft = agentsDrafts.get(key);
      // A refresh must not rebase a dirty edit over a newer file.
      agentsFile.version = draft?.version ?? data.version;
      S.agentsBody.value = draft?.content ?? data.body;
    }
    // A metadata-only read never unlocks a different file.
    const locked = Boolean(data?.truncated) || agentsFile?.version == null;
    S.agentsBody.readOnly = locked;
    S.agentsSave.disabled = locked || savingFiles.has(key);
    if (!editable) {
      if (S.contextTab === "agents") setContextTab("instructions");
      return;
    }
    S.agentsTab.textContent = name;
    S.agentsStatus.textContent = data.truncated ? "Too long to edit here; open the file on the machine." : "";
    S.agentsStatus.classList.remove("is-ok");
  }

    async function saveProjectAgents() {
    const file = agentsFile;
    if (!file || !S.currentId || S.agentsSave.disabled || !net.requireLive()) return;
    if (agentsFor !== projectKey()) return refreshProjectAgents();
    const current = () => file === agentsFile && agentsFor === projectKey();
    savingFiles.add(file.key);
    S.agentsSave.disabled = true;
    S.agentsStatus.textContent = "Saving…";
    S.agentsStatus.classList.remove("is-ok");
    const content = S.agentsBody.value;
    try {
      const data = await net.api("/chat/threads/" + file.id + "/project-agents", {
        method: "PUT",
        body: JSON.stringify({ content, binding: file.binding, version: file.version }),
      });
      // Typed while it saved: still unsaved, and kept in the box.
      const draft = agentsDrafts.get(file.key);
      if (draft?.content === content) agentsDrafts.delete(file.key);
      else if (draft && data.binding === file.binding) {
        draft.version = data.version;
        if (agentsFile?.key === file.key) agentsFile.version = draft.version;
      }
      if (!current()) return;
      agentsRead += 1;
      renderProjectAgents(data);
      if (agentsDrafts.has(file.key)) {
        S.agentsStatus.textContent = "New edits not saved.";
        return;
      }
      S.agentsStatus.textContent = "Saved. Applies from the next message.";
      S.agentsStatus.classList.add("is-ok");
    } catch (error) {
      if (current()) S.agentsStatus.textContent = "Not saved: " + ((error && error.message) || "error");
    } finally {
      savingFiles.delete(file.key);
      if (agentsFile?.key === file.key) S.agentsSave.disabled = S.agentsBody.readOnly;
    }
  }

    function renderProjectAgents(data) {
    agentsFor = projectKey();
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

    async function refreshProjectAgents(isProject) {
    const id = S.currentId;
    const read = ++agentsRead;
    const target = projectKey();
    const project = id && (isProject ?? sidebar.threadById(id)?.kind === "project");
    if (!project || target !== agentsFor) renderProjectAgents(null);
    if (!project) return;
    let data;
    try {
      // The body only for the open sheet; opening it reads again.
      data = await net.api("/chat/threads/" + id + "/project-agents" + (S.memoryOpen ? "" : "?meta=1"));
    } catch {
      data = { applicable: true, state: "error", reason: "" };
    }
    // Another chat opened meanwhile renders its own state.
    if (target === projectKey() && read === agentsRead) renderProjectAgents(data);
  }

    function queueMemorySave() {
    S.contextConflict = false;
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
    S.contextSaving = writeMemory();
    try {
      await S.contextSaving;
    } catch (error) {
      if (!S.contextConflict && net.isTransportError(error)) net.markDisconnected();
      sync.syncStatus();
      throw error;
    } finally { S.contextSaving = null; }
  }

  async function writeMemory(retried = false) {
    if (S.contextConflict) throw new Error("Context changed elsewhere. Your text is still here. Review it and edit again to save.");
    const edit = S.contextEdit;
    if (!S.pendingContext || S.pendingContext.revision !== S.contextRevision || S.pendingContext.edit !== edit) {
      S.pendingContext = { revision: S.contextRevision, edit, command_id: newSession() };
    }
    let data;
    try {
      data = await net.api("/chat/context", {
        method: "PUT",
        body: JSON.stringify({
          instructions: S.instructions,
          profile: S.profile,
          expected_revision: S.contextRevision,
          command_id: S.pendingContext.command_id,
        }),
      });
    } catch (error) {
      if (error.status !== 409 || retried) throw error;
      S.pendingContext = null;
      sync.acceptContext(await net.api("/chat/context"));
      return writeMemory(true);
    }
    if (data.revision < S.contextRevision) return;
    S.contextRevision = data.revision;
    S.contextBase = { instructions: data.instructions, profile: data.profile };
    S.pendingContext = null;
    if (edit === S.contextEdit) {
      S.memoryDirty = false;
      S.instructions = data.instructions;
      S.profile = data.profile;
      syncMemoryUi();
    }
    sync.syncStatus();
  }

    // This chat's memory switch: saved like the permission mode, one write
    // at a time behind any chat save. An unsent chat sends it on create.
    async function setThreadMemory(on) {
    const off = !on;
    const seq = ++memoryToggleSeq;
    S.threadMemoryOff = off;
    S.memoryToggleError = null;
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
    S.memoryToggleTask = task;
    S.saveChain = task.catch(() => {});
    try {
      const data = await task;
      if (id === S.currentId && seq === memoryToggleSeq && data) {
        S.threadMemoryOff = Boolean(data.memory_off);
        S.memoryToggleError = null;
      }
    } catch (error) {
      if (id === S.currentId && seq === memoryToggleSeq) {
        S.threadMemoryOff = !off;
        // Fail closed on send if turning memory off failed to persist.
        S.memoryToggleError = off ? error : null;
      }
      sync.showFailure("Could not change memory for this chat", error);
    } finally {
      if (S.memoryToggleTask === task) S.memoryToggleTask = null;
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
    editProjectAgents,
    hasAgentsDrafts: () => agentsDrafts.size > 0,
    syncProjectAgents,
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
