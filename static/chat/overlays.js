// Mobile sheets and overlay layer stack (push/drop/back).
import { S } from './state.js';
import { escapeHtml, sep } from './core.js';
import { closePool } from './poolbadge.js';

// Full-screen mobile sheets follow a downward drag on their head and close
// past a distance or flick; otherwise they spring back (CSS transition).
function attachSheetSwipe(sheet, headSelector, isSheet, close) {
  let start = null;
  const reset = () => {
    sheet.classList.remove("is-dragging");
    sheet.style.translate = "";
    sheet.style.opacity = "";
  };
  new MutationObserver(() => { if (!sheet.hidden) reset(); }).observe(sheet, { attributes: true, attributeFilter: ["hidden"] });
  sheet.addEventListener("pointerdown", (event) => {
    if (!isSheet() || event.button !== 0 || event.pointerType === "mouse") return;
    const head = event.target.closest(headSelector);
    if (!head || !sheet.contains(head) || event.target.closest("button, input, select, a")) return;
    start = { y: event.clientY, t: performance.now(), dy: 0, id: event.pointerId };
    try { head.setPointerCapture(event.pointerId); } catch (_) {}
  });
  sheet.addEventListener("pointermove", (event) => {
    if (!start || event.pointerId !== start.id) return;
    const dy = Math.max(0, event.clientY - start.y);
    if (!start.dy && dy < 4) return;
    start.dy = dy;
    sheet.classList.add("is-dragging");
    sheet.style.translate = `0 ${dy}px`;
    sheet.style.opacity = String(Math.max(0.5, 1 - dy / (sheet.clientHeight * 1.4)));
  });
  const end = (event) => {
    if (!start || event.pointerId !== start.id) return;
    const { dy, t } = start;
    start = null;
    const flick = dy / Math.max(1, performance.now() - t) > 0.6;
    sheet.classList.remove("is-dragging");
    if (dy > Math.min(140, sheet.clientHeight * 0.22) || (flick && dy > 24)) {
      // Keep the dragged offset; the hide transition carries it off-screen.
      sheet.style.translate = "0 100%";
      sheet.style.opacity = "0";
      close();
    } else {
      sheet.style.translate = "";
      sheet.style.opacity = "";
    }
  };
  sheet.addEventListener("pointerup", end);
  sheet.addEventListener("pointercancel", end);
}

function overlayDrop(kind) {
  FuseBack.drop("chat:" + kind);
}

// Layers that live inside the chat drawer. Opening a chat from the drawer
// must retire their history entries before the chat's own URL is written.
function dropDrawerLayers() {
  for (const kind of ["pop", "search", "history"]) overlayDrop(kind);
}

// Modal layers (the sheets here, a theme's dialog) make elements inert. Each
// element gets back the inert state it had before the first layer took it
// once the last layer holding it lets go, in whatever order they close.
const inertHolds = new Map();
function holdInert(layer, els) {
  els.forEach((el) => {
    if (!inertHolds.has(el)) inertHolds.set(el, { was: el.inert, by: new Set() });
    inertHolds.get(el).by.add(layer);
    el.inert = true;
  });
}
function releaseInert(layer) {
  inertHolds.forEach((hold, el) => {
    if (!hold.by.delete(layer) || hold.by.size) return;
    el.inert = hold.was;
    inertHolds.delete(el);
  });
}

// A modal sheet makes everything else on the chat root inert (its backdrop
// stays clickable) and puts back whatever inert state the drawer had set.
function modalInert(dialog, on) {
  if (!on) {
    releaseInert(dialog);
    return;
  }
  holdInert(dialog, [...S.root.children, document.querySelector("[data-fuse-dial]")].filter((el) =>
    el && el !== dialog && !el.contains(dialog) && !/backdrop/.test(el.className)));
}

// After a sheet closes, focus goes back to the control that opened it when
// focus was inside the sheet (now hidden) or nowhere.
function returnFocus(sheet, toggle) {
  const active = document.activeElement;
  if (active && active !== document.body && !sheet?.contains(active)) return;
  if (toggle && toggle.getClientRects().length && !toggle.disabled) toggle.focus({ preventScroll: true });
}

export function createOverlays(ctx) {
  const { agents, artifacts, context, panels, perms, picker, sidebar, sync, turns } = ctx;
    function overlayIsMobile() {
    return S.overlayMobile.matches;
  }

    function armOverlayGhost(el) {
    if (!overlayIsMobile()) {
      S.overlayGhostUntil = 0;
      S.overlayGhostRect = null;
      return;
    }
    S.overlayGhostUntil = performance.now() + 420;
    if (el && el.getBoundingClientRect) {
      const r = el.getBoundingClientRect();
      S.overlayGhostRect = { left: r.left - 8, right: r.right + 8, top: r.top - 8, bottom: r.bottom + 8 };
    } else {
      S.overlayGhostRect = null;
    }
  }

    // Mobile layers ride the site-wide back stack (FuseBack in back.js): back
  // closes the top one, and closing one from its own UI removes its entry.
  function overlayPush(kind) {
    if (!overlayIsMobile()) return;
    FuseBack.open("chat:" + kind, () => overlayCloseKind(kind, true));
  }

    function overlayCloseKind(kind, fromPop) {
    if (kind === "view") {
      if (fromPop) panels.closeViewMenuDom();
      else panels.setViewMenuOpen(false);
    } else if (kind === "memory") panels.setMemoryOpen(false);
    else if (kind === "skills") panels.setSkillsOpen(false);
    else if (kind === "perms") perms.setPermsOpen(false);
    else if (kind === "code") panels.setCodeOpen(false);
    else if (kind === "artifact") artifacts.setArtifactOpen(false);
    else if (kind === "picker") picker.closePicker();
    else if (kind === "history") sidebar.setHistoryOpen(false);
    else if (kind === "rewind") turns.closeRewind();
    else if (kind === "agent") agents.closeAgentView();
    else if (kind === "search") sidebar.setSearchOpen(false);
    else if (kind === "pop") closePop();
    else if (kind === "context") context.closeContextPop();
    else if (kind === "lightbox") panels.closeLightbox();
    else if (kind === "pool") closePool();
  }

    // Popovers shown and hidden from many call sites follow their [hidden]
  // attribute instead of wiring every one of them.
  function backLayerFollowsHidden(el, kind) {
    if (!el) return;
    const sync = () => {
      if (el.hidden) overlayDrop(kind);
      else overlayPush(kind);
    };
    new MutationObserver(sync).observe(el, { attributes: true, attributeFilter: ["hidden"] });
  }

    function closePop(restoreFocus) {
    if (S.pop) {
      const hadFocus = S.pop.contains(document.activeElement);
      S.pop.remove();
      overlayDrop("pop");
      S.popAnchor?.setAttribute("aria-expanded", "false");
      // A list repaint replaces the row: fall back to its new ⋯ button.
      const row = S.popRowKey && S.historyList?.querySelector(`[${S.popRowKey[0]}="${CSS.escape(S.popRowKey[1])}"] [data-row-more]`);
      row?.setAttribute("aria-expanded", "false");
      const back = [S.popAnchor, row, S.popReturn].find((el) => el?.isConnected);
      if (restoreFocus || hadFocus) back?.focus({ preventScroll: true });
    }
    S.pop = null;
    S.popAnchor = null;
    S.popReturn = null;
    S.popRowKey = null;
    S.historyList && S.historyList.querySelectorAll(".is-menu").forEach((el) => el.classList.remove("is-menu"));
  }

    // One item of a pop menu: its label, with an icon (markup) before it and a
  // quiet note at the row's end when it has them.
  function popItem(item) {
    const btn = document.createElement("button");
    btn.type = "button";
    // A choice among several (a sort, a filter) shows which one is on.
    if ("checked" in item) {
      btn.setAttribute("role", "menuitemradio");
      btn.setAttribute("aria-checked", String(Boolean(item.checked)));
    } else btn.setAttribute("role", "menuitem");
    btn.tabIndex = -1;
    if (item.icon) {
      btn.innerHTML = `${item.icon}<span>${escapeHtml(item.label)}</span>${item.note ? ` <small>${escapeHtml(item.note)}</small>` : ""}`;
      // A long name or note is cut in its row.
      if (item.note) btn.title = item.label + sep() + item.note;
    } else btn.textContent = item.label;
    if (item.danger) btn.className = "danger";
    btn.addEventListener("click", (event) => {
      event.preventDefault();
      // A command that opens its own UI (Rename, a dialog) takes focus itself.
      closePop(true);
      Promise.resolve(item.run()).catch((error) => sync.showFailure(`Could not ${item.label.charAt(0).toLowerCase()}${item.label.slice(1)}`, error));
    });
    return btn;
  }

    // Choices that belong together ({ label, items }): a switch beside its
  // label, or with `list` rows that scroll inside the menu.
  function popGroup({ label, items, list }) {
    const group = document.createElement("div");
    group.className = list ? "chat-pop-list" : "chat-pop-seg";
    group.setAttribute("role", "group");
    group.setAttribute("aria-label", label);
    group.append(...items.map(popItem));
    if (list) return group;
    const head = document.createElement("div");
    head.className = "chat-pop-head";
    head.innerHTML = `<p aria-hidden="true">${escapeHtml(label)}</p>`;
    head.append(group);
    return head;
  }

    function showPop(anchor, items, at) {
    closePop();
    // The row whose menu is open keeps .is-menu while the pop is up. closePop()
    // just stripped every flag, so stamp the owner here and remember its key:
    // a repaint replaces the row nodes, and syncHistoryFooter re-stamps them.
    const menuRow = anchor && anchor.closest ? anchor.closest("[data-history-item]") : null;
    if (menuRow) {
      const attr = ["data-thread", "data-draft"].find((name) => menuRow.hasAttribute(name)) || "data-project";
      S.popRowKey = [attr, menuRow.getAttribute(attr)];
      menuRow.classList.add("is-menu");
    }
    S.pop = document.createElement("div");
    S.pop.className = "chat-pop";
    S.pop.setAttribute("role", "menu");
    items.forEach((item, index) => {
      // A destructive item always stands apart from the ones above it.
      const prev = items[index - 1];
      if (item.danger && prev && !prev.danger) {
        const rule = document.createElement("div");
        rule.className = "chat-pop-sep";
        rule.setAttribute("role", "separator");
        S.pop.appendChild(rule);
      }
      S.pop.appendChild(item.items ? popGroup(item) : popItem(item));
    });
    // Arrow keys walk the items (sideways too in a switch); Tab or Escape
    // leaves and returns to the trigger.
    S.pop.addEventListener("keydown", (event) => {
      const list = [...S.pop.querySelectorAll('[role^="menuitem"]')];
      const i = list.indexOf(document.activeElement);
      const to = { ArrowDown: i + 1, ArrowUp: i - 1, Home: 0, End: list.length - 1 }[event.key];
      const side = { ArrowLeft: "previousElementSibling", ArrowRight: "nextElementSibling" }[event.key];
      if (side && list[i]?.parentElement.matches(".chat-pop-seg")) {
        event.preventDefault();
        list[i][side]?.focus();
      } else if (to !== undefined) {
        event.preventDefault();
        list[(to + list.length) % list.length]?.focus();
      } else if (event.key === "Escape" || event.key === "Tab") {
        event.preventDefault();
        event.stopPropagation();
        closePop(true);
      }
    });
    document.body.appendChild(S.pop);
    S.popReturn = document.activeElement;
    S.popAnchor = anchor && anchor.matches?.("button") ? anchor : null;
    S.popAnchor?.setAttribute("aria-haspopup", "menu");
    S.popAnchor?.setAttribute("aria-expanded", "true");
    overlayPush("pop");
    const rect = anchor ? anchor.getBoundingClientRect() : null;
    const width = S.pop.offsetWidth;
    const height = S.pop.offsetHeight;
    let left = at ? at.x : rect.right - width;
    let top = at ? at.y : rect.bottom + 4;
    if (left < 8) left = 8;
    if (left + width > window.innerWidth - 8) left = window.innerWidth - width - 8;
    if (top + height > window.innerHeight - 8) top = Math.max(8, (at ? at.y : rect.top) - height - 4);
    S.pop.style.left = left + "px";
    S.pop.style.top = top + "px";
    S.pop.querySelector('.chat-pop-list > [aria-checked="true"]')?.scrollIntoView({ block: "nearest" });
    S.pop.querySelector('[role^="menuitem"]')?.focus({ preventScroll: true });
  }

  return {
    armOverlayGhost,
    backLayerFollowsHidden,
    closePop,
    overlayIsMobile,
    overlayPush,
    showPop,
    attachSheetSwipe,
    dropDrawerLayers,
    overlayDrop,
  };
}

export { attachSheetSwipe, dropDrawerLayers, holdInert, modalInert, overlayDrop, releaseInert, returnFocus };
