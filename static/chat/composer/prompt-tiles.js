// The prompt library's category tiles and icons, for composer/library.js and
// for chat-empty-boot.js, which draws the tiles before first paint (the theme
// templates load both before chat.js). A classic script, so the markup and the
// icons are written once. tests/js/prompt-tiles.test.cjs keeps TILES in step
// with the catalog (prompt-catalog.js, 80 KB), which the tiles do not wait for.
window.FusePromptTiles = (() => {
  const TILES = [
    { id: "build", name: "Fix & build", icon: "wrench", count: 6 },
    { id: "review", name: "Review & refactor", icon: "review", count: 6 },
    { id: "bugs", name: "Bug hunting", icon: "bug", count: 7 },
    { id: "security", name: "Security", icon: "shield", count: 8 },
    { id: "perf", name: "Performance", icon: "gauge", count: 6 },
    { id: "frontend", name: "Frontend & UI", icon: "layout", count: 6 },
    { id: "testing", name: "Testing", icon: "flask", count: 4 },
    { id: "ops", name: "Ship & operate", icon: "rocket", count: 5 },
    { id: "design", name: "Design & decide", icon: "layers", count: 6 },
    { id: "docs", name: "Understand & document", icon: "book", count: 5 },
  ];
  const ICONS = {
    wrench: '<path d="M10.2 2.4a3.4 3.4 0 0 0-3.9 4.5L2.4 10.8a1.3 1.3 0 0 0 1.8 1.8l3.9-3.9a3.4 3.4 0 0 0 4.5-3.9l-2 2-1.7-.4-.4-1.7z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/>',
    review: '<path d="M2.5 3.5h11M2.5 7h7M2.5 10.5h5" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/><path d="m10 11 1.6 1.6L14 10" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>',
    bug: '<rect x="4.5" y="5" width="7" height="8" rx="3.5" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M8 5v8M2.5 8h2M11.5 8h2M3 4l2 1.5M13 4l-2 1.5M3 12.5l2-1.3M13 12.5l-2-1.3" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>',
    shield: '<path d="M8 1.8l4.6 1.7v3.9c0 2.9-1.9 5.4-4.6 6.4-2.7-1-4.6-3.5-4.6-6.4V3.5z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/>',
    gauge: '<path d="M2.5 11a5.5 5.5 0 1 1 11 0" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/><path d="M8 11l3-3.5" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>',
    layout: '<rect x="2.2" y="2.5" width="11.6" height="11" rx="1.4" fill="none" stroke="currentColor" stroke-width="1.3"/><path d="M2.2 6h11.6M6.5 6v7.5" stroke="currentColor" stroke-width="1.3"/>',
    flask: '<path d="M6.2 2.5h3.6M6.8 2.5v4L3.3 12.6a.9.9 0 0 0 .8 1.4h7.8a.9.9 0 0 0 .8-1.4L9.2 6.5v-4" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/>',
    rocket: '<path d="M9.5 2.5c2.3.2 3.8 1.7 4 4L9 11 5 7z M5 7 3 7.5 2 10l2.5-.5M9 11l-.5 2L6 14l.5-2.5" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/>',
    layers: '<path d="M8 2 14 5 8 8 2 5z M2 8l6 3 6-3M2 11l6 3 6-3" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/>',
    book: '<path d="M2.5 3.5c2-.8 3.8-.6 5.5.6 1.7-1.2 3.5-1.4 5.5-.6v9c-2-.8-3.8-.6-5.5.6-1.7-1.2-3.5-1.4-5.5-.6z M8 4.1v9" fill="none" stroke="currentColor" stroke-width="1.2" stroke-linejoin="round"/>',
    eye: '<path d="M1.5 8S4 3.5 8 3.5 14.5 8 14.5 8 12 12.5 8 12.5 1.5 8 1.5 8z" fill="none" stroke="currentColor" stroke-width="1.3"/><circle cx="8" cy="8" r="2" fill="none" stroke="currentColor" stroke-width="1.3"/>',
    back: '<path d="M10 3 5 8l5 5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>',
    close: '<path d="M3.5 3.5l9 9M12.5 3.5l-9 9" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/>',
    search: '<circle cx="7" cy="7" r="4.4" fill="none" stroke="currentColor" stroke-width="1.5"/><path d="M10.4 10.4L13.8 13.8" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/>',
  };
  const icon = (name, size = 16) => `<svg viewBox="0 0 16 16" width="${size}" height="${size}" aria-hidden="true">${ICONS[name] || ""}</svg>`;
  const escapeHtml = (value) => String(value || "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");

  // The tile grid an empty chat opens on.
  function tilesHtml() {
    return '<div class="chat-library-body"><div class="chat-library-tiles" role="group" aria-label="Prompt library">' + TILES.map((c) =>
      `<button type="button" class="chat-library-tile" data-library-cat="${c.id}">${icon(c.icon, 18)}<span class="chat-library-tile-name">${escapeHtml(c.name)}</span><span class="chat-library-tile-count">${c.count} prompts</span></button>`).join("") +
      "</div></div>";
  }

  return { TILES, icon, tilesHtml };
})();
