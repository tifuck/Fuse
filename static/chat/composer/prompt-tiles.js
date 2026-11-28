// The prompt library's category tiles (composer/library.js) without their
// prompts: an empty chat draws them at once, before the catalog
// (prompt-catalog.js, 80 KB) loads. tests/js/prompt-tiles.test.cjs keeps them
// in step with the catalog.
export const TILES = [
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
