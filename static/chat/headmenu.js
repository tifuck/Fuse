// The header's ⋯ menu, the same in every view: [data-head-more] opens
// [data-head-menu] (role=menu), just before the assistant's avatar (and, in
// Tail, the pane's toggle) at the bar's end. The theme draws both
// and may add items of its own after the shared ones; the runtime's hooks
// inside it (data-terminal-toggle, data-memory-toggle, data-skills-toggle,
// data-view-toggle, data-notif-toggle) work as they would in the bar.
// Arrow keys wrap, Home/End jump, Tab or Escape close it and refocus ⋯, a
// click outside closes it, and an item's click runs and closes it (a
// checkbox item keeps the focus on ⋯). [data-head-proxy="CSS"] stands in for
// a bar button a narrow bar folds away ([data-head-fold]): it shows while
// that button does and clicks it. A sheet opened from the menu or a folded
// button hands the focus back to ⋯ when it closes.
import { S } from './state.js';

export function createHeadMenu() {
  const btn = S.root.querySelector("[data-head-more]");
  const menu = S.root.querySelector("[data-head-menu]");
  if (!btn || !menu) return { close() {} };
  const shown = (el) => el.getClientRects().length > 0;
  const items = () => [...menu.querySelectorAll("[role=menuitem], [role=menuitemcheckbox]")].filter(shown);

  // A checkbox item says its state with aria-checked; the runtime writes
  // aria-pressed, as it does on a bar button.
  function syncChecks() {
    menu.querySelectorAll("[role=menuitemcheckbox][aria-pressed]").forEach((item) => {
      const on = item.getAttribute("aria-pressed") === "true" ? "true" : "false";
      if (item.getAttribute("aria-checked") !== on) item.setAttribute("aria-checked", on);
    });
  }

  function syncProxies() {
    menu.querySelectorAll("[data-head-proxy]").forEach((item) => {
      const source = S.root.querySelector(item.dataset.headProxy);
      const hide = !source || source.hidden;
      if (item.hidden !== hide) item.hidden = hide;
    });
  }

  function setOpen(open, refocus) {
    if (open === !menu.hidden) return;
    if (open) {
      syncProxies();
      syncChecks();
    }
    menu.hidden = !open;
    btn.setAttribute("aria-expanded", String(open));
    if (open) items()[0]?.focus({ preventScroll: true });
    else if (refocus) btn.focus({ preventScroll: true });
  }

  btn.addEventListener("click", (event) => {
    event.preventDefault();
    event.stopPropagation();
    setOpen(menu.hidden);
  });

  // Capture: some items stop their click (Skills). The item runs first; the
  // menu closes after it.
  menu.addEventListener("click", (event) => {
    const item = event.target.closest?.("[role=menuitem], [role=menuitemcheckbox]");
    if (!item || !menu.contains(item)) return;
    const proxy = item.dataset.headProxy;
    if (proxy) {
      event.preventDefault();
      setOpen(false);
      S.root.querySelector(proxy)?.click();
      return;
    }
    setTimeout(() => setOpen(false, item.getAttribute("role") === "menuitemcheckbox"));
  }, true);

  menu.addEventListener("keydown", (event) => {
    const list = items();
    const at = list.indexOf(document.activeElement);
    const to = { ArrowDown: at + 1, ArrowUp: at - 1, Home: 0, End: list.length - 1 }[event.key];
    if (to !== undefined) {
      event.preventDefault();
      list[(to + list.length) % list.length]?.focus();
    } else if (event.key === "Tab") {
      event.preventDefault();
      setOpen(false, true);
    }
  });

  menu.addEventListener("focusout", (event) => {
    if (event.relatedTarget && !menu.contains(event.relatedTarget) && event.relatedTarget !== btn) setOpen(false);
  });

  document.addEventListener("click", (event) => {
    if (!menu.hidden && !menu.contains(event.target) && !btn.contains(event.target)) setOpen(false);
  });

  // Capture, ahead of the runtime's Escape (which would close the drawer or
  // arm Stop); Escape in a terminal is the shell's.
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape" || menu.hidden || event.target.closest?.("[data-terminal]")) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    setOpen(false, true);
  }, true);

  new MutationObserver(syncChecks).observe(menu, { subtree: true, attributes: true, attributeFilter: ["aria-pressed"] });

  // A sheet whose toggle is out of sight (in the closed menu, or folded off
  // a narrow bar) cannot take the focus back; the runtime's first "false" at
  // load closes nothing.
  const bar = S.root.querySelector("[data-chat-bar]") || menu;
  new MutationObserver((records) => {
    records.forEach(({ target, oldValue }) => {
      if (oldValue !== "true" || target.getAttribute("aria-expanded") !== "false" || target === btn || shown(target)) return;
      setTimeout(() => {
        const active = document.activeElement;
        if ((!active || active === document.body) && shown(btn)) btn.focus({ preventScroll: true });
      });
    });
  }).observe(bar, { subtree: true, attributes: true, attributeOldValue: true, attributeFilter: ["aria-expanded"] });

  return { close: () => setOpen(false) };
}
