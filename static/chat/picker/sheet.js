// Picker button/sheet placement, composer hint.
import { S } from '../state.js';
import { sep } from '../core.js';
import { renderPool } from '../poolbadge.js';
import { shortModelName } from './list.js';
import { agentLive } from '../agents/live.js';

const PICKER_CHEV =
  '<svg class="chat-picker-chev" viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M3.5 6l4.5 4.5L12.5 6" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>';

// A held toast leaves this soon at the earliest, so a fast action never
// flashes one in and out within a frame or two.
const HINT_MIN_HELD_MS = 500;

// `fault`: true for an error, "warn" for a limit or a guardrail.
const toneOf = (fault) => (fault === "warn" ? "warn" : fault ? "err" : "idle");

export function createSheet(ctx) {
  const { composer, context, list, net, overlays, perms, sidebar } = ctx;
  // Chat notices are the site's toasts (fuseUI.toast in app.js), keyed
  // "chat:<key>". key -> { ctrl, text, mode: "hint" | "hold" | "pin", at }.
  const toasts = new Map();
  // Send asked for a model (Choose a model first): the pick sends the message.
  let sendOnPick = false;

  function live(key) {
    const entry = toasts.get(key);
    if (entry && entry.ctrl.el.isConnected) return entry;
    toasts.delete(key);
    return null;
  }

  function show(key, mode, text, opts) {
    if (!window.fuseUI) return;
    const ctrl = window.fuseUI.toast({ key: "chat:" + key, msg: text, ...opts });
    window.clearTimeout(toasts.get(key)?.release);
    toasts.set(key, { ctrl, text, mode, at: Date.now() });
  }

  function drop(key) {
    const entry = live(key);
    toasts.delete(key);
    if (entry) {
      window.clearTimeout(entry.release);
      entry.ctrl.close();
    }
  }

    // Something that already happened; it times out. One toast per tone, so
  // a newer hint replaces the last instead of piling up.
    function setHint(text, fault, duration, title) {
    if (!text) return;
    const kind = toneOf(fault);
    show("hint:" + kind, "hint", text, { kind, title, ttl: duration ?? undefined });
  }

    // A toast owned by `key` (e.g. "stop:<run id>") for an action in flight:
  // it stays until releaseHint(key). Pass duration null for one that also
  // times out normally.
    function holdHint(key, text, fault = false, duration = 0, title) {
    const held = live(key);
    if (held && held.mode === "hold" && held.text === text) {
      window.clearTimeout(held.release);
      held.release = 0;
      return;
    }
    show(key, "hold", text, { kind: toneOf(fault), title, ttl: duration ?? undefined });
  }

    // Ends a held toast: closes it, or turns it into a timed `text`.
    function releaseHint(key, text, fault) {
    const held = key && live(key);
    if (!held || held.mode !== "hold") return;
    window.clearTimeout(held.release);
    const wait = HINT_MIN_HELD_MS - (Date.now() - held.at);
    if (wait > 0) {
      held.release = window.setTimeout(() => releaseHint(key, text, fault), wait);
      return;
    }
    if (text) show(key, "hint", text, { kind: toneOf(fault) });
    else drop(key);
  }

    function heldHints() {
    return [...toasts.keys()].filter((key) => live(key)?.mode === "hold");
  }

    // A toast that stays until the user closes it (or the chat changes). An
  // action ({label, run}) adds a button that runs it and closes the toast.
    function pinHint(key, text, action = null) {
    show(key, "pin", text, {
      kind: "warn",
      ttl: 0,
      actionLabel: action?.label,
      onAction: action ? () => { action.run(); unpinHint(key); } : undefined,
    });
  }

    function unpinHint(key) {
    [...toasts.keys()].forEach((k) => {
      if ((!key || k === key) && live(k)?.mode === "pin") drop(k);
    });
  }

    // A new chat starts clean: the last chat's toasts leave with it.
    function defaultHint() {
    [...toasts.keys()].forEach(drop);
    modelsHint();
  }

    function modelsHint() {
    if (!S.allModels.length && !S.config.models_refreshing) {
      show("no-models", "pin", "No models are unlocked yet.", {
        kind: "warn",
        ttl: 0,
        actionLabel: "Open Sources",
        onAction: () => { window.location.href = "/sources"; },
      });
    }
  }

    function closePicker() {
    sendOnPick = false;
    const wasOpen = S.pickerOpen;
    S.pickerOpen = false;
    if (S.pickerMenuEl) S.pickerMenuEl.hidden = true;
    const btn = S.pickerHost.querySelector(".chat-picker-btn");
    if (btn) btn.setAttribute("aria-expanded", "false");
    if (wasOpen) {
      overlays.armOverlayGhost(S.pickerMenuEl?.querySelector("[data-picker-close]"));
      overlays.overlayDrop("picker");
    }
  }

    // Never fall through to the chat picker while the child snapshot is loading.
    function agentModel() {
    if (!S.agentsOpen || !S.agentViewId) return null;
    const row = S.agentRun || S.agentsRows.find((item) => String(item.id) === S.agentViewId);
    const current = row?.model || "";
    const pending = row?.next_model || "";
    const id = pending || current;
    return {
      run: S.agentViewId, generation: row?.delivery_generation || "", current, pending,
      model: S.modelsById.get(id) || { id, name: id || "Loading…", type: "" },
      effort: pending ? "" : row?.reasoning_effort || "",
      editable: Boolean(current && agentLive(row.status) && !row.cancel_requested && !row.restarted),
    };
  }

    const agentPickerKey = (a) => a ? JSON.stringify([a.run, a.generation, a.current, a.pending, a.effort, a.editable]) : "";
    const saving = new Set();

    async function chooseModel(id, dismiss = false) {
    const agent = agentModel();
    if (!S.pickerOpen || agentPickerKey(agent) !== S.pickerHost.dataset.agentModel) return;
    if (!agent) return list.selectModel(id, dismiss || id === S.modelId);
    if (!agent.editable || saving.has(agent.run) || (id !== agent.current && !S.modelsById.has(id))) return;
    closePicker();
    const btn = S.pickerHost.querySelector(".chat-picker-btn");
    btn?.focus({ preventScroll: true });
    if (id === agent.model.id) return;
    saving.add(agent.run);
    btn?.setAttribute("aria-busy", "true");
    try {
      await net.api("/chat/runs/" + encodeURIComponent(agent.run) + "/model", {
        method: "PUT", body: JSON.stringify({ model: id, expected: agent.model.id, generation: agent.generation }),
      });
    } catch (error) {
      setHint(error.message || "Could not change the subagent model.", true);
    } finally {
      saving.delete(agent.run);
      btn?.removeAttribute("aria-busy");
      if (S.agentViewId === agent.run) ctx.pollAgentView();
    }
  }

    // A subagent snapshot can bring a model or effort the button lacks.
    function syncAgentPicker() {
    if (agentPickerKey(agentModel()) !== (S.pickerHost.dataset.agentModel || "")) renderPickerButton();
  }

    function openPicker() {
    if (!S.allModels.length) return;
    const agent = agentModel();
    if (agent && (!agent.editable || saving.has(agent.run))) return;
    perms.setPermsOpen(false);
    S.pickerOpen = true;
    overlays.overlayPush("picker");
    S.pickerFilter = "";
    S.pickerPinId = agent ? agent.model.id : S.modelId;
    // With no model chosen nothing is highlighted, so a second Enter picks nothing.
    S.pickerIndex = list.filteredModels().findIndex((model) => model.id === S.pickerPinId);
    const btn = S.pickerHost.querySelector(".chat-picker-btn");
    const search = S.pickerMenuEl && S.pickerMenuEl.querySelector(".chat-picker-search");
    if (S.pickerMenuEl) S.pickerMenuEl.hidden = false;
    if (btn) btn.setAttribute("aria-expanded", "true");
    // Focus would pop the touch keyboard on mobile; the sheet stays keyboard-free until tapped.
    if (search) {
      search.value = "";
      if (!S.pickerSheetQuery.matches) search.focus();
      else S.pickerMenuEl.focus({ preventScroll: true });
    }
    list.renderPickerList();
    placePicker();
  }

    // A turn with no model chosen: the picker opens instead. `send`: the
    // composer's text goes as soon as a model is picked.
    function askForModel(send) {
    if (!S.allModels.length) return;
    setHint(send ? "Choose a model to send this message." : "Choose a model first.", "warn");
    if (!S.pickerOpen) openPicker();
    sendOnPick = Boolean(send);
  }

    function takeSendOnPick() {
    const send = sendOnPick;
    sendOnPick = false;
    return send;
  }

    // Flush with the composer's right edge (the send button), wherever the
    // model button sits in the row.
    function placePicker() {
    const edge = S.form?.querySelector("[data-chat-send]") || S.pickerHost.querySelector(".chat-picker-btn");
    composer.placeComposerPop(S.pickerMenuEl, edge, 26 * 16, true);
  }

    function renderPickerButton() {
    renderPool();
    const agent = agentModel();
    if (S.pickerOpen && (agentPickerKey(agent) !== S.pickerHost.dataset.agentModel || !S.allModels.length)) closePicker();
    const model = agent ? agent.model : context.currentModel();
    S.pickerHost.dataset.agentModel = agentPickerKey(agent);
    const refocus = agent && S.pickerHost.querySelector(".chat-picker-btn") === document.activeElement;
    const focused = S.pickerMenuEl?.contains(document.activeElement) ? document.activeElement : null;
    S.pickerHost.innerHTML = "";
    // On mobile the sheet lives on the chat root, outside pickerHost; drop it
    // too or every re-render leaves an orphaned sheet behind.
    S.pickerMenuEl?.remove();
    S.pickerMenuEl = null;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "chat-picker-btn";
    btn.setAttribute("aria-haspopup", "dialog");
    btn.setAttribute("aria-expanded", S.pickerOpen ? "true" : "false");
    if (!model && !S.allModels.length) {
      btn.disabled = true;
      btn.innerHTML = S.config.models_refreshing ? "<span>Loading models…</span>" : "<span>No models</span>";
      S.pickerHost.appendChild(btn);
      return;
    }
    if (model) {
      const effort = agent ? agent.effort : list.currentEffort();
      const think = agent && !effort ? "" : list.effortLabel(effort, model);
      btn.disabled = Boolean(agent && (!agent.editable || !S.allModels.length));
      const prefix = agent?.pending ? "Next: " : "";
      btn.innerHTML = `${sidebar.providerLogo(model.type)}<span></span><small></small>${btn.disabled ? "" : PICKER_CHEV}`;
      btn.querySelector("span").textContent = prefix + model.name;
      btn.querySelector("span").dataset.short = prefix + shortModelName(model.name);
      btn.querySelector("small").textContent = think;
      list.paintEffort(btn.querySelector("small"), effort, model);
      btn.title = (agent ? "Subagent model: " : "") + (think ? model.id + sep() + think : model.id);
    } else {
      // Choose a model first: nothing is picked for this chat yet.
      btn.classList.add("is-unset");
      btn.innerHTML = `<span data-short="Choose model">Choose model</span>${PICKER_CHEV}`;
      btn.title = "Choose a model before sending";
    }
    if (agent?.pending) btn.title = `Running on ${agent.current}. Next step: ${model.id}`;
    if (agent) btn.setAttribute("aria-label", btn.title);
    if (btn.disabled) btn.setAttribute("aria-haspopup", "false");
    btn.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      if (S.pickerOpen) closePicker();
      else openPicker();
    });
    S.pickerHost.appendChild(btn);
    if (refocus) btn.focus({ preventScroll: true });
    S.pickerMenuEl = renderPickerSheet(agent);
    if (S.pickerSheetQuery.matches) {
      // A fixed sheet cannot live here: transformed/backdrop-filtered composer
      // ancestors (glass dock) would turn it into a contained, clipped box.
      S.root.appendChild(S.pickerMenuEl);
    } else {
      S.pickerHost.appendChild(S.pickerMenuEl);
    }
    S.pickerMenuEl.hidden = !S.pickerOpen;
    if (S.pickerOpen) {
      // A redraw while open keeps the query and the focus it had.
      const search = S.pickerMenuEl.querySelector(".chat-picker-search");
      search.value = S.pickerFilter;
      if (focused) (focused.matches(".chat-picker-search") ? search : S.pickerMenuEl).focus({ preventScroll: true });
      list.renderPickerList();
      placePicker();
    }
  }

    function renderPickerSheet(agent) {
    const menu = document.createElement("div");
    menu.className = "chat-picker-menu" + (S.pickerSheetQuery.matches ? " is-sheet" : "");
    menu.setAttribute("role", "dialog");
    menu.setAttribute("aria-label", agent ? "Subagent model" : "Model picker");
    menu.tabIndex = -1;
    menu.innerHTML =
      '<div class="chat-picker-head"><p>' + (agent ? "Subagent model" : S.modelId ? "Model" : "Choose a model") + '</p><button type="button" class="chat-menu-close chat-picker-done" data-picker-close aria-label="Close"><svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg></button></div>' +
      '<div class="chat-picker-searchrow"><svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="7" cy="7" r="4.4" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M10.4 10.4L13.8 13.8" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg><input type="search" class="chat-picker-search" placeholder="Search models" aria-label="Search models" aria-controls="chat-picker-list" aria-autocomplete="list"><kbd class="chat-picker-kbd" aria-hidden="true">esc</kbd></div>' +
      '<div class="chat-picker-list" id="chat-picker-list" role="listbox" aria-label="Models"></div>' +
      '<div class="chat-picker-thinking-host"></div>';
    if (agent) {
      const footer = menu.querySelector(".chat-picker-thinking-host");
      if (agent.pending) {
        const keep = document.createElement("button");
        keep.type = "button";
        keep.className = "chat-picker-empty";
        keep.textContent = "Cancel switch · Keep " + (S.modelsById.get(agent.current)?.name || agent.current);
        keep.addEventListener("click", () => chooseModel(agent.current));
        footer.appendChild(keep);
      } else {
        footer.innerHTML = '<p class="chat-picker-empty">Switches at this subagent’s next step.</p>';
      }
    }
    overlays.attachSheetSwipe(menu, ".chat-picker-head", () => menu.classList.contains("is-sheet"), closePicker);
    const search = menu.querySelector(".chat-picker-search");
    search.addEventListener("input", () => {
      S.pickerFilter = search.value;
      S.pickerIndex = 0;
      list.renderPickerList();
    });
    search.addEventListener("keydown", (event) => {
      const items = list.filteredModels();
      if (event.key === "ArrowDown") {
        event.preventDefault();
        S.pickerIndex = Math.min(items.length - 1, S.pickerIndex + 1);
        list.renderPickerList({ activeOnly: true });
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        S.pickerIndex = Math.max(0, S.pickerIndex - 1);
        list.renderPickerList({ activeOnly: true });
      } else if (event.key === "Enter") {
        event.preventDefault();
        if (items[S.pickerIndex]) chooseModel(items[S.pickerIndex].id, true);
      } else if (event.key === "Escape") {
        event.preventDefault();
        closePicker();
        const btn = S.pickerHost.querySelector(".chat-picker-btn");
        if (btn) btn.focus();
      }
    });
    menu.addEventListener("click", (event) => {
      event.stopPropagation();
      const closeBtn = event.target.closest("[data-picker-close]");
      if (closeBtn) {
        event.preventDefault();
        closeBtn.blur();
        closePicker();
        const btn = S.pickerHost.querySelector(".chat-picker-btn");
        if (btn && !S.pickerSheetQuery.matches) btn.focus();
        return;
      }
      const star = event.target.closest("[data-star]");
      if (star) {
        event.preventDefault();
        list.toggleFavorite(star.getAttribute("data-star"));
        // The re-render drops the clicked star; keep typing and arrows working.
        if (!S.pickerSheetQuery.matches) menu.querySelector(".chat-picker-search")?.focus();
        return;
      }
      const target = event.target.closest("button[data-id]");
      if (target) {
        const id = target.getAttribute("data-id");
        chooseModel(id);
      }
    });
    menu.addEventListener("input", (event) => {
      const slider = event.target.closest("[data-effort-slider]");
      if (!slider) return;
      const effort = list.modelEfforts()[Number(slider.value)];
      if (effort) list.setEffort(effort);
    });
    return menu;
  }

    // A gesture over a nested scroller (code pane, thinking peek, table) that
  // can still move that way scrolls it, not the transcript, and must not
  // break the follow.
  function innerScrolls(target, dy, root = S.thread) {
    for (let el = target instanceof Element ? target : null; el && el !== root; el = el.parentElement) {
      if (el.scrollHeight <= el.clientHeight + 1) continue;
      const oy = getComputedStyle(el).overflowY;
      if (oy !== "auto" && oy !== "scroll") continue;
      if (dy < 0 ? el.scrollTop > 0 : el.scrollTop + el.clientHeight < el.scrollHeight - 1) return true;
    }
    return false;
  }

  return {
    askForModel,
    closePicker,
    defaultHint,
    heldHints,
    holdHint,
    innerScrolls,
    modelsHint,
    pinHint,
    placePicker,
    releaseHint,
    renderPickerButton,
    setHint,
    syncAgentPicker,
    takeSendOnPick,
    unpinHint,
  };
}
