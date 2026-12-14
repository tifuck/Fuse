// Grants menu: hosts, modes, revoke, refresh.
import { S } from '../state.js';
import { escapeHtml } from '../core.js';
import { returnFocus } from '../overlays.js';

let permsMenuEl = null;

let threadPermData = null;

// The chat threadPermData was read for.
let threadPermFor = null;

let permsFilter = "";

const PERMS_ICON_X = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M4 4l8 8M12 4l-8 8" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';

const PERMS_ICON_LOCK = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><rect x="3.5" y="7" width="9" height="6.5" rx="1.5" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M5.5 7V5.3a2.5 2.5 0 0 1 5 0V7" fill="none" stroke="currentColor" stroke-width="1.3"/></svg>';

const PERMS_ICON_DIR = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M2 4.5c0-.6.4-1 1-1h3.2l1.4 1.5H13c.6 0 1 .4 1 1v6c0 .6-.4 1-1 1H3c-.6 0-1-.4-1-1z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>';

const PERMS_ICON_FILE = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M4 2h5l3 3v9H4z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/><path d="M9 2v3h3" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>';

const PERMS_MODES = [
  { id: "ask", label: "Ask", hint: "Calls outside these folders wait for your answer." },
  { id: "auto", label: "Auto", hint: "A reviewer model reviews each call and allows routine ones. Dangerous commands and secrets still ask." },
  { id: "bypass", label: "Bypass", hint: "No prompts. Read-only projects still apply." },
];

// Auto's description names who judges: the local model (nothing leaves the
// network) or Jev through the user's OpenRouter key.
function autoJudgeText(judge) {
  if (judge && judge.kind === "local") {
    return `The local judge (${judge.model || "local model"}) reviews each call on this network and allows routine ones. Dangerous commands and secrets still ask.`;
  }
  if (judge && judge.kind === "jev") {
    return "Jev (TypeSafe, through OpenRouter with your key) reviews each call and allows routine ones. Dangerous commands and secrets still ask.";
  }
  return PERMS_MODES[1].hint;
}

const PERMS_TAGS = { temp: "temp", work: "workspace", session: "this chat", host: "always" };

// The last read is another chat's until this chat's own lands.
function permData() {
  return threadPermFor === S.currentId ? threadPermData : null;
}

function permHostList() {
  const data = permData();
  return Array.isArray(data && data.hosts) ? data.hosts : [];
}

// Middle-truncate paths: the leading directories give way first so the
// last segment (the part that tells two grants apart) stays readable.
function permPathHtml(path) {
  const trimmed = path.replace(/[\\/]+$/, "");
  const cut = Math.max(trimmed.lastIndexOf("/"), trimmed.lastIndexOf("\\"));
  const head = cut > 0 ? path.slice(0, cut + 1) : "";
  const tail = cut > 0 ? path.slice(cut + 1) : path;
  return (head ? `<span class="chat-perms-path-head">${escapeHtml(head)}</span>` : "") +
    `<span class="chat-perms-path-tail">${escapeHtml(tail)}</span>`;
}

function permRowHtml(row) {
  const action = row.grant
    ? `<button type="button" class="chat-perms-x" data-perm-revoke aria-label="Remove access to ${escapeHtml(row.path)}" title="Remove access">${PERMS_ICON_X}</button>`
    : `<span class="chat-perms-x is-fixed" role="img" aria-label="Built in" title="Built in: always allowed">${PERMS_ICON_LOCK}</span>`;
  return `<li class="chat-perms-row${row.grant ? "" : " is-fixed"}"${row.grant ? ` data-perm-grant="${Number(row.grant)}"` : ""}>` +
    `<span class="chat-perms-icon">${row.kind === "file" ? PERMS_ICON_FILE : PERMS_ICON_DIR}</span>` +
    `<span class="chat-perms-path" title="${escapeHtml(row.path)}">${permPathHtml(row.path)}</span>` +
    `<span class="chat-perms-tag is-${row.tag}">${PERMS_TAGS[row.tag]}</span>${action}</li>`;
}

function paintPermsList() {
  const listEl = permsMenuEl && permsMenuEl.querySelector("[data-perms-list]");
  if (!listEl) return;
  if (!permData()) {
    listEl.innerHTML = `<p class="chat-perms-empty">${S.currentId ? "Loading…" : "Access appears here once the chat starts."}</p>`;
    return;
  }
  const q = permsFilter.trim().toLowerCase();
  const threadHost = Number(threadPermData.thread_host_id);
  const hosts = [...permHostList()].sort((a, b) => (Number(b.id) === threadHost) - (Number(a.id) === threadHost));
  const groups = hosts.map((h) => {
    const name = String(h.host || "host");
    const rows = [];
    (h.roots || []).forEach((r) => {
      if (r && r.path) rows.push({ path: String(r.path), kind: "dir", tag: r.kind === "work" ? "work" : "temp" });
    });
    (h.grants || []).forEach((g) => {
      rows.push({ path: (g.kind === "env" ? "secret $" : "") + String(g.value || ""), kind: g.kind === "file" || g.kind === "env" ? "file" : "dir", tag: g.scope === "host" ? "host" : "session", grant: g.id });
    });
    const shown = q && !name.toLowerCase().includes(q) ? rows.filter((r) => r.path.toLowerCase().includes(q)) : rows;
    if (!shown.length) return "";
    const granted = (h.grants || []).length;
    return `<section class="chat-perms-group"><p><span class="chat-perms-host">${escapeHtml(name)}</span>` +
      (Number(h.id) === threadHost ? '<span class="chat-perms-here">this chat</span>' : "") +
      `<span class="chat-perms-count">${granted ? `${granted} granted` : ""}</span></p>` +
      `<ul aria-label="${escapeHtml(name)}">${shown.map(permRowHtml).join("")}</ul></section>`;
  }).join("");
  listEl.innerHTML = groups || `<p class="chat-perms-empty">${q ? "No machines or folders match." : "No machines yet."}</p>`;
}

export function createMenu(ctx) {
  const { composer, net, overlays, picker, queue, sync } = ctx;
    const permHost = S.root.querySelector("[data-perm-host]");

    let autoAvailable = Boolean(S.config.auto);
    S.autoJudge = S.config.auto_judge || null;

    function permMode() {
    return S.threadBypass ? "bypass" : (S.threadAuto ? "auto" : "ask");
  }

  // An unsent chat shows the mode it will be created in: its project's own
  // default, else the account default. A change stays local until the send.
  function applyNewChatMode() {
    const project = S.pendingProject;
    const defaults = S.config.permission_defaults || {};
    const mode = (project && project.default_permissions) || defaults[project ? "project" : "chat"] || "ask";
    S.threadBypass = mode === "bypass";
    S.threadAuto = mode === "auto" && autoAvailable;
    queue.syncPermChip();
  }

    // The permissions menu mirrors the model picker: filter row on top, one
  // group per machine (the chat's own machine first), single-line rows, and
  // the mode control at the foot where the picker keeps thinking effort.
  function bindPermsMenu(menu) {
    const search = menu.querySelector("[data-perms-search]");
    menu.addEventListener("click", (event) => event.stopPropagation());
    menu.querySelector("[data-perms-close]")?.addEventListener("click", () => setPermsOpen(false));
    search.addEventListener("input", () => {
      permsFilter = search.value;
      paintPermsList();
    });
    menu.addEventListener("keydown", (event) => {
      if (event.key !== "Escape") return;
      event.preventDefault();
      event.stopPropagation();
      if (search.value) {
        search.value = "";
        permsFilter = "";
        paintPermsList();
        search.focus();
        return;
      }
      setPermsOpen(false);
      if (S.permChip) S.permChip.focus();
    });
    const modes = menu.querySelector("[data-perms-modes]");
    modes.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-perms-mode]");
      if (btn && !btn.disabled) setPermMode(btn.getAttribute("data-perms-mode"));
    });
    // Radio pattern: arrows move to and pick the next enabled mode.
    modes.addEventListener("keydown", (event) => {
      const step = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 }[event.key];
      if (!step) return;
      event.preventDefault();
      const live = [...modes.querySelectorAll("[data-perms-mode]")].filter((btn) => !btn.disabled);
      const next = live[(live.indexOf(document.activeElement) + step + live.length) % live.length];
      next.focus();
      next.click();
    });
    menu.querySelector("[data-perms-list]").addEventListener("click", (event) => {
      const btn = event.target.closest("[data-perm-revoke]");
      if (btn) revokePermGrant(btn);
    });
  }

    function renderPermsMenu() {
    if (!permHost) return;
    if (permsMenuEl) permsMenuEl.remove();
    const menu = document.createElement("div");
    menu.className = "chat-perms-menu" + (S.pickerSheetQuery.matches ? " is-sheet" : "");
    menu.setAttribute("role", "dialog");
    menu.setAttribute("aria-label", "Permissions");
    menu.tabIndex = -1;
    menu.hidden = true;
    menu.innerHTML =
      '<div class="chat-picker-head"><p>Permissions</p><button type="button" class="chat-menu-close" data-perms-close aria-label="Close"><svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg></button></div>' +
      '<div class="chat-picker-searchrow"><svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="7" cy="7" r="4.4" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M10.4 10.4L13.8 13.8" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg><input type="search" class="chat-picker-search" data-perms-search placeholder="Filter machines and folders" aria-label="Filter machines and folders" autocomplete="off" spellcheck="false"><kbd class="chat-picker-kbd" aria-hidden="true">esc</kbd></div>' +
      '<div class="chat-perms-list" data-perms-list></div>' +
      '<div class="chat-perms-foot"><div class="chat-perms-mode"><p class="chat-perms-mode-label" aria-hidden="true">Mode</p><div class="chat-perms-modes" data-perms-modes role="radiogroup" aria-label="Permission mode" aria-describedby="chat-perms-hint">' +
      PERMS_MODES.map((m) => `<button type="button" role="radio" aria-checked="false" data-perms-mode="${m.id}">${m.label}</button>`).join("") +
      '</div></div><p class="chat-perms-hint" id="chat-perms-hint" data-perms-hint></p></div>';
    const search = menu.querySelector("[data-perms-search]");
    if (search) search.value = permsFilter;
    bindPermsMenu(menu);
    // Phones get the model picker's full-screen sheet, portaled to the chat
    // root for the same reason (composer ancestors would contain it).
    overlays.attachSheetSwipe(menu, ".chat-picker-head", () => menu.classList.contains("is-sheet"), () => setPermsOpen(false));
    if (S.pickerSheetQuery.matches) S.root.appendChild(menu);
    else permHost.appendChild(menu);
    permsMenuEl = menu;
    paintPermsPanel();
  }

    function placePermsMenu() {
    composer.placeComposerPop(permsMenuEl, S.permChip, 30 * 16, true);
  }

    function setPermsOpen(open) {
    const next = Boolean(open);
    if (!permHost) return;
    if (next === S.permsOpen) {
      if (next) refreshPerms();
      return;
    }
    S.permsOpen = next;
    if (next) {
      picker.closePicker();
      overlays.overlayPush("perms");
      if (!permsMenuEl) renderPermsMenu();
      else permsMenuEl.classList.toggle("is-sheet", S.pickerSheetQuery.matches);
      const search = permsMenuEl && permsMenuEl.querySelector("[data-perms-search]");
      if (search) search.value = "";
      permsFilter = "";
      if (permsMenuEl) permsMenuEl.hidden = false;
      paintPermsPanel();
      placePermsMenu();
      // Same rule as the model picker: focus would pop the phone keyboard.
      if (search && !S.pickerSheetQuery.matches) search.focus({ preventScroll: true });
      else permsMenuEl?.focus({ preventScroll: true });
      refreshPerms();
    } else {
      overlays.armOverlayGhost(permsMenuEl?.querySelector("[data-perms-close]"));
      overlays.overlayDrop("perms");
      if (permsMenuEl) permsMenuEl.hidden = true;
      returnFocus(permsMenuEl, S.permChip);
    }
    queue.syncPermChip();
  }

    function paintPermsPanel() {
    paintPermsMode();
    paintPermsList();
  }

    function paintPermsMode() {
    if (!permsMenuEl) return;
    const mode = permMode();
    permsMenuEl.querySelectorAll("[data-perms-mode]").forEach((btn) => {
      const id = btn.getAttribute("data-perms-mode");
      const on = id === mode;
      btn.classList.toggle("is-on", on);
      btn.setAttribute("aria-checked", on ? "true" : "false");
      btn.tabIndex = on ? 0 : -1;
      btn.disabled = id === "auto" && !autoAvailable && !on;
      btn.title = btn.disabled ? "Auto needs the local permission judge or an OpenRouter key on Sources." : "";
    });
    const hint = permsMenuEl.querySelector("[data-perms-hint]");
    if (hint) {
      const spec = PERMS_MODES.find((m) => m.id === mode) || PERMS_MODES[0];
      hint.textContent = (mode === "auto" ? autoJudgeText(S.autoJudge) : spec.hint) + (autoAvailable ? "" : " Auto needs the local permission judge or an OpenRouter key on Sources.");
    }
  }

    async function revokePermGrant(btn) {
    const row = btn.closest("[data-perm-grant]");
    const gid = Number(row && row.getAttribute("data-perm-grant"));
    if (!gid || !permData()) return;
    // A read already in flight would bring the row back.
    permsRead += 1;
    // Drop the row at once; a failure reloads the real list.
    const neighbour = (row.nextElementSibling && row.nextElementSibling.matches("[data-perm-grant]") && row.nextElementSibling) ||
      (row.previousElementSibling && row.previousElementSibling.matches("[data-perm-grant]") && row.previousElementSibling);
    const nextId = neighbour && neighbour.getAttribute("data-perm-grant");
    threadPermData = {
      ...threadPermData,
      hosts: permHostList().map((h) => ({ ...h, grants: (h.grants || []).filter((g) => Number(g.id) !== gid) })),
    };
    paintPermsList();
    if (!S.pickerSheetQuery.matches && permsMenuEl) {
      const target = (nextId && permsMenuEl.querySelector(`[data-perm-grant="${nextId}"] [data-perm-revoke]`)) ||
        permsMenuEl.querySelector("[data-perms-search]");
      if (target) target.focus({ preventScroll: true });
    }
    try {
      await net.api(`/chat/permissions/grants/${encodeURIComponent(gid)}`, { method: "DELETE" });
    } catch (error) {
      if (error && error.status === 404) return;
      sync.showFailure("Could not remove access", error);
      refreshPerms();
    }
  }

    // The newest read: an older answer, or one a revoke outdated, is dropped.
    let permsRead = 0;

    async function refreshPerms() {
    const id = S.currentId;
    if (!id) return;
    if (!permsMenuEl) renderPermsMenu();
    const read = ++permsRead;
    // A mode pick saving now or made meanwhile: the answer's mode may predate it.
    const mode = modeSavingFor(id) ? -1 : modeSeq;
    try {
      const data = await net.api(`/chat/threads/${encodeURIComponent(id)}/permissions`);
      // Another chat opened meanwhile: its mode and pending asks are its own.
      if (id !== S.currentId || read !== permsRead) return;
      threadPermData = data;
      threadPermFor = id;
      if (mode === modeSeq && !modeSavingFor(id)) {
        S.threadBypass = Boolean(threadPermData.bypass);
        S.threadAuto = Boolean(threadPermData.auto);
      }
      autoAvailable = Boolean(threadPermData.auto_available);
      if ("auto_judge" in threadPermData) S.autoJudge = threadPermData.auto_judge || null;
      if (threadPermData.auto_available === false) S.threadAuto = false;
      queue.seedPendingPermCards(threadPermData);
      queue.syncPermChip();
      paintPermsPanel();
    } catch (error) {
      if (id !== S.currentId || read !== permsRead) return;
      const listEl = permsMenuEl && permsMenuEl.querySelector("[data-perms-list]");
      if (listEl && !permData()) listEl.innerHTML = '<p class="chat-perms-empty">Could not load permissions.</p>';
    }
  }

    // Picks made while an earlier one is still saving; only the newest shows.
    let modeSeq = 0;
    // Mode writes not answered yet, per thread id.
    const modeSaving = new Map();
    const modeSavingFor = (id) => modeSaving.get(id) || 0;

  // The owner of the server the chat's model runs on, when another user
  // shares it (chat_config families[].shared_by); "" otherwise.
  function sharedOwner() {
    const family = S.families.find((item) => (item.models || []).some((model) => model.id === S.modelId));
    return (family && family.shared_by) || "";
  }

  // Bypass on a shared server lets its owner's model run anything here:
  // "auto", "ask" or "bypass" as the user answers, null when closed.
  function askSharedBypass() {
    const owner = sharedOwner();
    if (!owner || typeof window.fuseChoose !== "function") return Promise.resolve("bypass");
    const model = S.modelsById.get(S.modelId);
    const choices = autoAvailable ? [{ label: "Use Auto", value: "auto" }] : [];
    choices.push({ label: "Keep asking", value: "ask" }, { label: "Bypass anyway", value: "bypass", danger: true });
    return window.fuseChoose(
      `${model ? model.name : S.modelId} runs on a server shared by ${owner}. With Bypass it can run anything on your machines without asking. ` +
      (autoAvailable ? "Use Auto instead?" : "Keep asking instead?"),
      choices,
    );
  }

  // A shared model picked while Bypass is on: the same question. The
  // picker (picker/list.js selectModel) calls this and its send waits.
  S.askOnModelPick = () => {
    if (!S.threadBypass || !sharedOwner()) return null;
    return askSharedBypass().then((pick) => (pick === "auto" || pick === "ask" ? setPermMode(pick) : null));
  };

    async function setPermMode(mode) {
    if (mode === permMode()) return;
    if (mode === "auto" && !autoAvailable) return;
    if (mode === "bypass" && sharedOwner()) {
      const asked = S.currentId;
      const pick = await askSharedBypass();
      // The answer is for the chat it was asked in.
      if (S.currentId !== asked) return;
      if (pick !== "bypass") {
        if (pick === "auto" || pick === "ask") await setPermMode(pick);
        return;
      }
      if (mode === permMode()) return;
    }
    if (!S.currentId) {
      S.threadBypass = mode === "bypass";
      S.threadAuto = mode === "auto";
      queue.syncPermChip();
      return;
    }
    // The whole mode, not a change from the one on screen, which may be an
    // earlier pick that is not saved yet.
    const body = mode === "bypass" ? { bypass_permissions: true } : { bypass_permissions: false, auto_permissions: mode === "auto" };
    const id = S.currentId;
    const seq = ++modeSeq;
    S.threadBypass = mode === "bypass";
    if (mode !== "bypass") S.threadAuto = mode === "auto";
    queue.syncPermChip();
    // One write at a time, behind any chat save, at the revision the last
    // one left. Sent side by side, a quick Bypass, Ask, Bypass reused a
    // revision: the last was refused (409) and the server kept Ask.
    const task = S.saveChain.then(async () => {
      // Another chat opened while this waited: S.serverRevision is that
      // chat's, this one's is on its list row.
      const row = id === S.currentId ? null : S.threads.concat(S.archivedThreads).find((item) => item.id === id);
      if (id !== S.currentId && !row) throw new Error("The chat closed before its mode was saved.");
      const data = await net.api(`/chat/threads/${encodeURIComponent(id)}`, {
        method: "PATCH",
        body: JSON.stringify({ ...body, expected_revision: row ? row.revision : S.serverRevision }),
      });
      if (data && data.revision != null) {
        if (id === S.currentId) S.serverRevision = data.revision;
        else {
          // Left during the write: the next one for this chat reads its list row.
          const listed = row || S.threads.concat(S.archivedThreads).find((item) => item.id === id);
          if (listed) listed.revision = data.revision;
        }
      }
      return data;
    });
    S.saveChain = task.catch(() => {});
    modeSaving.set(id, modeSavingFor(id) + 1);
    try {
      const data = await task.finally(() => {
        const left = modeSavingFor(id) - 1;
        if (left > 0) modeSaving.set(id, left);
        else modeSaving.delete(id);
      });
      // Another chat opened meanwhile, or a newer pick is still saving: this
      // answer's mode is not the one to show.
      if (id !== S.currentId || seq !== modeSeq) return;
      if (data && Object.prototype.hasOwnProperty.call(data, "bypass_permissions")) S.threadBypass = Boolean(data.bypass_permissions);
      if (data && Object.prototype.hasOwnProperty.call(data, "auto_permissions")) S.threadAuto = Boolean(data.auto_permissions);
      if (S.threadBypass) {
        S.permCards.clear();
        queue.renderPermQueue();
      }
    } catch (error) {
      // Show what the server kept: the mode before this pick may never have
      // been saved either.
      if (id === S.currentId) {
        if (seq === modeSeq) refreshPerms();
        sync.showFailure("Could not change permission mode", error);
      }
    }
    if (id === S.currentId) queue.syncPermChip();
  }

  return {
    applyNewChatMode,
    paintPermsMode,
    paintPermsPanel,
    permHost,
    placePermsMenu,
    refreshPerms,
    renderPermsMenu,
    setPermsOpen,
    get permsFilter() { return permsFilter; },
    set permsFilter(value) { permsFilter = value; },
    get permsMenuEl() { return permsMenuEl; },
    set permsMenuEl(value) { permsMenuEl = value; },
    get threadPermData() { return permData(); },
    set threadPermData(value) { threadPermData = value; },
  };
}

export { permsFilter, permsMenuEl, threadPermData };
