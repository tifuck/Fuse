// The look picker: a live preview over tabs of big tiles for style, animal,
// colour, accessory and motion, drawn with the avatar renderer. Tiles hold
// still; the preview moves (tap it to cycle the moods).
import { catalog, normalize, render } from "../avatar/render.js";
import { esc } from "./md.js";

const TABS = [
  { id: "style", label: "Style" },
  { id: "animal", label: "Animal" },
  { id: "palette", label: "Colour" },
  { id: "accessory", label: "Extra" },
  { id: "motion", label: "Motion" },
];
const MOODS = ["idle", "thinking", "working", "needs", "done", "sleeping", "error"];
const MOOD_LABEL = { idle: "Idle", thinking: "Thinking", working: "Working", needs: "Needs you", done: "Done", sleeping: "Asleep", error: "Something failed" };

let uid = 0;

export function mountPicker(host, { spec, onChange }) {
  let look = normalize(spec);
  let tab = "style";
  let mood = 0;
  const id = "pk" + ++uid;
  host.innerHTML = '<div class="as-pick">' +
    '<div class="as-pick-top"><button type="button" class="as-pick-prev" data-cycle aria-label="Preview. Tap to see each mood."></button>' +
    '<span class="as-pick-mood" data-mood aria-live="polite"></span></div>' +
    '<div class="as-tabs" role="tablist" aria-label="Look">' + TABS.map((t) =>
      '<button type="button" role="tab" id="' + id + "-" + t.id + '" data-tab="' + t.id + '" aria-controls="' + id + '-panel">' + t.label + "</button>").join("") + "</div>" +
    '<div class="as-tiles" id="' + id + '-panel" role="radiogroup" data-tiles></div>' +
    '<div class="as-custom" data-custom hidden><label><span>Body</span><input type="color" data-color="body"></label><label><span>Accent</span><input type="color" data-color="accent"></label></div>' +
    "</div>";
  const $ = (s) => host.querySelector(s);
  const prev = $("[data-cycle]");
  const tiles = $("[data-tiles]");
  const custom = $("[data-custom]");

  function preview() {
    const state = MOODS[mood];
    prev.innerHTML = render(look, state, { uid: id + "-prev" });
    $("[data-mood]").textContent = MOOD_LABEL[state];
  }

  function options() {
    if (tab === "style") return catalog.styles;
    if (tab === "animal") return catalog.animals;
    if (tab === "palette") return catalog.palettes;
    if (tab === "accessory") return catalog.accessories;
    return catalog.motions;
  }

  function drawTiles() {
    host.querySelectorAll("[data-tab]").forEach((b) => {
      const on = b.dataset.tab === tab;
      b.setAttribute("aria-selected", String(on));
      b.tabIndex = on ? 0 : -1;
    });
    const keepFocus = tiles.contains(document.activeElement);
    tiles.setAttribute("aria-labelledby", id + "-" + tab);
    tiles.dataset.kind = tab;
    tiles.innerHTML = options().map((o) => {
      const pickedSpec = { ...look, [tab]: o.id, motion: tab === "motion" ? o.id : "still" };
      const on = look[tab] === o.id;
      return '<button type="button" class="as-tile" role="radio" aria-checked="' + on + '" data-v="' + esc(o.id) + '">' +
        render(pickedSpec, tab === "motion" ? "working" : "idle", { uid: id + "-" + tab + "-" + o.id }) + "<span>" + esc(o.label) + "</span></button>";
    }).join("");
    if (keepFocus) {
      const selected = tiles.querySelector('[data-v="' + CSS.escape(String(look[tab] ?? "")) + '"]');
      (selected || tiles.querySelector(".as-tile"))?.focus({ preventScroll: true });
    }
    custom.hidden = !(tab === "palette" && look.palette === "custom");
    if (!custom.hidden) {
      const c = catalog.palettes.find((p) => p.id === "mint").colors;
      custom.querySelector('[data-color="body"]').value = look.body || c.body;
      custom.querySelector('[data-color="accent"]').value = look.accent || c.accent;
    }
  }

  function set(next, redraw = true) {
    look = normalize(next);
    preview();
    if (redraw) drawTiles();
    onChange(look);
  }

  host.addEventListener("click", (e) => {
    const t = e.target.closest("[data-tab]");
    if (t) {
      tab = t.dataset.tab;
      drawTiles();
      return;
    }
    const tile = e.target.closest(".as-tile");
    if (tile) {
      const next = { ...look, [tab]: tile.dataset.v };
      if (tab === "palette" && tile.dataset.v === "custom" && !look.body) {
        const c = catalog.palettes.find((p) => p.id === "mint").colors;
        next.body = c.body;
        next.accent = c.accent;
      }
      try { navigator.vibrate && navigator.vibrate(6); } catch (_) {}
      set(next);
      return;
    }
    if (e.target.closest("[data-cycle]")) {
      mood = (mood + 1) % MOODS.length;
      preview();
    }
  });
  host.querySelector('[role="tablist"]').addEventListener("keydown", (e) => {
    if (e.key !== "ArrowRight" && e.key !== "ArrowLeft") return;
    const i = TABS.findIndex((t) => t.id === tab);
    tab = TABS[(i + (e.key === "ArrowRight" ? 1 : TABS.length - 1)) % TABS.length].id;
    drawTiles();
    host.querySelector('[data-tab="' + tab + '"]').focus();
  });
  custom.addEventListener("input", (e) => {
    const k = e.target.dataset.color;
    if (k) set({ ...look, [k]: e.target.value.toLowerCase() }, false);
  });

  preview();
  drawTiles();
  return {
    set(next) {
      look = normalize(next);
      preview();
      drawTiles();
    },
  };
}
