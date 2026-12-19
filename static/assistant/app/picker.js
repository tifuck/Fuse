// Companion first. A live portrait above still thumbnails, shared by setup
// and settings. Mood previews never change the stored look.
import { catalog, normalize, render } from "../avatar/render.js";
import { esc } from "./md.js";
import { ICONS } from "./cards.js";
import { shuffleLook } from "./setup-flow.js";

const TABS = [
  { id: "animal", label: "Buddy" },
  { id: "palette", label: "Colour" },
  { id: "accessory", label: "Extra" },
  { id: "style", label: "Style" },
  { id: "motion", label: "Motion" },
];
const MOODS = ["idle", "thinking", "working", "needs", "done", "sleeping", "error"];
const MOOD_LABEL = { idle: "Idle", thinking: "Thinking", working: "Working", needs: "Needs you", done: "Done", sleeping: "Asleep", error: "Something failed" };

let uid = 0;

export function mountPicker(host, { spec, onChange }) {
  let look = normalize(spec);
  let tab = "animal";
  let mood = 0;
  const id = "pk" + ++uid;
  host.innerHTML = '<div class="as-pick as-studio">' +
    '<div class="as-studio-head"><div class="as-pick-top"><button type="button" class="as-pick-prev" data-cycle aria-label="Preview next mood"></button>' +
    '<div class="as-studio-tools"><b data-companion></b>' +
    '<button type="button" data-cycle aria-label="Preview next mood"><span data-mood aria-live="polite"></span> ›</button>' +
    '<button type="button" data-shuffle>' + ICONS.dice + ' Shuffle</button>' +
    '<button type="button" data-story hidden>Try Storybook</button></div></div>' +
    '<div class="as-tabs" role="tablist" aria-label="Look">' + TABS.map((t) =>
      '<button type="button" role="tab" id="' + id + "-" + t.id + '" data-tab="' + t.id + '" aria-controls="' + id + '-panel">' + t.label + "</button>").join("") + "</div>" +
    '</div><div id="' + id + '-panel" role="tabpanel">' +
    '<div class="as-tiles" role="radiogroup" data-tiles></div>' +
    '<div class="as-custom" data-custom hidden><label><span>Body</span><input type="color" data-color="body"></label><label><span>Accent</span><input type="color" data-color="accent"></label></div></div></div>';
  const $ = (s) => host.querySelector(s);
  const prev = $("[data-cycle]");
  const tiles = $("[data-tiles]");
  const custom = $("[data-custom]");

  function preview() {
    const state = MOODS[mood];
    prev.innerHTML = render(look, state, { uid: id + "-prev" });
    $("[data-companion]").textContent = catalog.animals.find((a) => a.id === look.animal).label;
    $("[data-mood]").textContent = MOOD_LABEL[state];
    $("[data-story]").hidden = look.style === "story";
  }

  function options() {
    if (tab === "style" || tab === "animal") {
      const set = tab === "style" ? "styles" : "animals";
      const favorites = catalog.favorites[set];
      return [...catalog[set]].sort((a, b) => Number(favorites.includes(b.id)) - Number(favorites.includes(a.id)));
    }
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
    tiles.parentElement.setAttribute("aria-labelledby", id + "-" + tab);
    tiles.setAttribute("aria-labelledby", id + "-" + tab);
    const changedTab = tiles.dataset.kind && tiles.dataset.kind !== tab;
    tiles.dataset.kind = tab;
    tiles.innerHTML = options().map((o) => {
      const pickedSpec = { ...look, [tab]: o.id, motion: tab === "motion" ? o.id : "still" };
      const on = look[tab] === o.id;
      return '<button type="button" class="as-tile" role="radio" tabindex="' + (on ? 0 : -1) + '" aria-checked="' + on + '" data-v="' + esc(o.id) + '">' +
        render(pickedSpec, tab === "motion" ? "working" : "idle", { uid: id + "-" + tab + "-" + o.id }) + "<span>" + esc(o.label) + "</span></button>";
    }).join("");
    custom.hidden = !(tab === "palette" && look.palette === "custom");
    if (!custom.hidden) {
      const c = catalog.palettes.find((p) => p.id === "mint").colors;
      custom.querySelector('[data-color="body"]').value = look.body || c.body;
      custom.querySelector('[data-color="accent"]').value = look.accent || c.accent;
    }
    if (changedTab && host.getBoundingClientRect().top < $(".as-studio-head").getBoundingClientRect().top) {
      host.scrollIntoView({ block: "start" });
    }
    if (keepFocus) {
      const selected = tiles.querySelector('[aria-checked="true"]');
      selected.focus({ preventScroll: true });
      (custom.hidden ? selected : custom).scrollIntoView({ block: "nearest" });
    }
  }

  function set(next, redraw = true) {
    look = normalize(next);
    preview();
    if (redraw) drawTiles();
    onChange(look);
  }

  host.addEventListener("click", (e) => {
    if (e.target.closest("[data-story]")) {
      set({ ...look, style: "story" });
      prev.focus({ preventScroll: true });
      return;
    }
    if (e.target.closest("[data-shuffle]")) {
      set(shuffleLook(catalog, look));
      return;
    }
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
  tiles.addEventListener("keydown", (e) => {
    const step = { ArrowRight: 1, ArrowLeft: -1, ArrowUp: -1, ArrowDown: 1 }[e.key];
    if (!step) return;
    e.preventDefault();
    const buttons = [...tiles.children];
    buttons[(buttons.indexOf(e.target) + step + buttons.length) % buttons.length].click();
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
