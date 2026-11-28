// The sidebar's saved state, applied to the chat root before first paint.
// chat.html loads this as the root's first child; the template renders the
// default (collapsed). chat.js applies the same values again when it starts
// (sidebar/drawer.js: historyCollapsedPrefs, applyHistoryWidth) and so finds
// nothing to change: keep the keys and the width bounds in step with it.
// Likewise a new chat's missing title (sidebar/threads.js) and the chat list
// a phone opens on (chat/boot.js).
(function () {
  const script = document.currentScript;
  const root = script && script.parentElement;
  if (!root) return;
  try {
    const saved = (JSON.parse(localStorage.getItem("fuse.chat.historyCollapsed.v1") || "{}") || {}).console;
    root.classList.toggle("history-collapsed", typeof saved === "boolean" ? saved : true);
  } catch (_) {}
  try {
    const width = Number(localStorage.getItem("fuse.chat.historyWidth")) || 0;
    if (width >= 14 * 16 && width <= 30 * 16) root.style.setProperty("--chat-history", width + "px");
  } catch (_) {}
  const linked = new URLSearchParams(location.search).get("t");
  if (!linked) root.classList.add("is-untitled");
  // A phone opens on the list unless it links a chat; a reload opens on
  // whichever of the two it left (boot.js takeResume, which this only reads).
  if (window.matchMedia("(max-width: 800px)").matches) {
    let list = !linked;
    try {
      const raw = sessionStorage.getItem("fuse.chat.resume.v1");
      const saved = raw && performance.getEntriesByType("navigation")[0]?.type === "reload" ? JSON.parse(raw) : null;
      if (saved && saved.url === location.pathname + location.search) list = Boolean(saved.list);
    } catch (_) {}
    if (list) root.classList.add("is-history", "history-home");
  }
  script.remove();
})();
