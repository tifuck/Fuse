// The settings sheet: every setup step, editable later. A bottom sheet on a
// phone (drag it down to close), a side panel on a wide screen. Each change
// saves at once.
import { render, catalog, normalize } from "../avatar/render.js";
import { ASSISTANT_LABEL } from "../label.js";
import { FEATURES, INVOLVEMENTS, LEVELS } from "./state.js";
import { mountPicker } from "./picker.js";
import { featuresField, involvementField, levelField, quietField, readSettings, toggle } from "./forms.js";
import { esc } from "./md.js";
import { ICONS } from "./cards.js";

const label = (list, id) => (list.find((x) => x.id === id) || {}).label || id;

// settings.open_on: where /start (the installed app's start page) lands.
const openOn = (name) => [
  { id: "assistant", label: name, line: "Your ongoing conversation and activity." },
  { id: "chat", label: "Chats", line: "Your chats and projects." },
];

function openOnField(name, value) {
  return '<div class="as-choices" role="radiogroup" aria-label="Open Fuse on">' + openOn(name).map((o) =>
    '<label class="as-choice"><input type="radio" name="open_on" value="' + o.id + '"' + (o.id === value ? " checked" : "") + ">" +
    '<span class="as-choice-t"><b>' + esc(o.label) + "</b><small>" + esc(o.line) + '</small></span><i class="as-radio" aria-hidden="true"></i></label>').join("") + "</div>";
}

function modelName(models, id) {
  if (!id) return "None chosen";
  for (const g of models) {
    const m = g.models.find((x) => x.id === id);
    if (m) return m.name;
  }
  return id;
}

// The models grouped by provider as radio choices; a filter above a long list.
function modelField(models, value) {
  const count = models.reduce((n, g) => n + g.models.length, 0);
  if (!count) return '<p class="as-empty">No models are available to you.</p>';
  let html = count > 12 ? '<label class="as-namefield"><span>Filter</span><input data-filter type="search" autocomplete="off" spellcheck="false"></label>' : "";
  for (const g of models) {
    if (!g.models.length) continue;
    html += '<section data-mgroup><h3 class="as-lede">' + esc(g.title) + '</h3><div class="as-choices" role="radiogroup" aria-label="' + esc(g.title) + '">' +
      g.models.map((m) => '<label class="as-choice" data-find="' + esc((m.name + " " + m.id + " " + g.title).toLowerCase()) + '">' +
        '<input type="radio" name="model" value="' + esc(m.id) + '"' + (m.id === value ? " checked" : "") + ">" +
        '<span class="as-choice-t"><b>' + esc(m.name) + "</b>" + (m.name !== m.id ? "<small>" + esc(m.id) + "</small>" : "") +
        '</span><i class="as-radio" aria-hidden="true"></i></label>').join("") + "</div></section>";
  }
  return html;
}

function filterModels(scope, query) {
  const q = query.trim().toLowerCase();
  scope.querySelectorAll("[data-mgroup]").forEach((group) => {
    let shown = 0;
    group.querySelectorAll("[data-find]").forEach((choice) => {
      choice.hidden = Boolean(q) && !choice.dataset.find.includes(q);
      if (!choice.hidden) shown++;
    });
    group.hidden = !shown;
  });
}

function projectFields(projects, overrides) {
  if (!projects.length) return "";
  return '<h3>Project overrides</h3><p class="as-lede">Default follows the reach above. An override replaces it for that project.</p>' +
    projects.map(({ id, name }) => '<label class="as-project"><span>' + esc(name) + '</span><select data-project="' + esc(id) + '">' +
      '<option value="">Default</option>' + LEVELS.map((l) => '<option value="' + l.id + '"' + (overrides?.[id] === l.id ? ' selected' : '') + '>' + l.label + '</option>').join('') + '</select></label>').join('');
}

function lookLine(avatar) {
  const a = normalize(avatar);
  const style = catalog.styles.find((s) => s.id === a.style)?.label || a.style;
  const animal = catalog.animals.find((s) => s.id === a.animal)?.label || a.animal;
  const pal = catalog.palettes.find((s) => s.id === a.palette)?.label || a.palette;
  return style + " " + animal.toLowerCase() + ", " + pal.toLowerCase();
}

export function openSheet(ctx, start = "root") {
  if (document.querySelector(".as-sheet[open]")) return;
  const dlg = document.createElement("dialog");
  dlg.className = "as-sheet";
  dlg.setAttribute("aria-labelledby", "as-sheet-h");
  dlg.innerHTML = '<div class="as-sheet-in"><div class="as-grab" data-grab aria-hidden="true"><i></i></div>' +
    '<header class="as-sheet-head" data-grab><button type="button" class="as-ib" data-back aria-label="Back" hidden>' + ICONS.back + "</button>" +
    '<h2 id="as-sheet-h">Settings</h2><span class="as-saved" data-saved aria-live="polite"></span>' +
    '<button type="button" class="as-ib" data-close aria-label="Close">' + ICONS.x + "</button></header>" +
    '<div class="as-sheet-body" data-page></div></div>';
  (document.querySelector(".as") || document.body).append(dlg);
  const page = dlg.querySelector("[data-page]");
  const title = dlg.querySelector("#as-sheet-h");
  const backBtn = dlg.querySelector("[data-back]");
  const saved = dlg.querySelector("[data-saved]");
  let current = "root";
  let nameTimer = 0;
  let lookTimer = 0;
  let savedTimer = 0;
  let patchChain = Promise.resolve();
  let pending = 0;
  let pendingName = null;
  let pendingLook = null;

  const p = () => ctx.profile();
  let desiredName = p().name;

  function status(text, err) {
    clearTimeout(savedTimer);
    saved.textContent = text;
    saved.classList.toggle("is-err", Boolean(err));
    if (text === "Saved") savedTimer = setTimeout(() => (saved.textContent = ""), 1600);
  }

  function redrawRoot() {
    if (current !== "root" || !dlg.isConnected || dlg.classList.contains("is-leaving")) return;
    const activeGo = document.activeElement?.closest?.("[data-go]")?.dataset.go;
    const activeSetup = Boolean(document.activeElement?.closest?.("[data-setup]"));
    page.innerHTML = pages.root();
    if (activeGo) page.querySelector('[data-go="' + CSS.escape(activeGo) + '"]')?.focus({ preventScroll: true });
    else if (activeSetup) page.querySelector("[data-setup]")?.focus({ preventScroll: true });
  }

  function patch(url, method, body, onFail) {
    pending += 1;
    status("Saving\u2026");
    patchChain = patchChain.then(async () => {
      try {
        const res = await ctx.api(url, { method, body });
        ctx.setProfile(res.profile);
        if (typeof res.model === "string") ctx.setModel(res.model);
        redrawRoot();
        pending -= 1;
        if (pending === 0) status("Saved");
      } catch (error) {
        onFail && onFail();
        pending -= 1;
        status(error.message || "Not saved", true);
      }
    });
    return patchChain;
  }

  function flushName() {
    clearTimeout(nameTimer);
    nameTimer = 0;
    if (!pendingName || pendingName === desiredName) {
      pendingName = null;
      return;
    }
    const value = pendingName;
    pendingName = null;
    desiredName = value;
    patch("/assistant/profile", "PATCH", { name: value }, () => {
      if (desiredName === value && !pendingName) desiredName = p().name;
    });
  }

  function flushLook() {
    clearTimeout(lookTimer);
    lookTimer = 0;
    if (!pendingLook) return;
    const look = pendingLook;
    pendingLook = null;
    patch("/assistant/avatar", "PUT", look);
  }

  function flushPending() {
    flushName();
    flushLook();
  }

  const pages = {
    root() {
      const s = p().settings || {};
      const on = FEATURES.filter((f) => s.features && s.features[f.id]).map((f) => f.label);
      const row = (id, head, sub) => '<button type="button" class="as-srow" data-go="' + id + '"><span><b>' + esc(head) + "</b><small>" + esc(sub) + "</small></span>" + ICONS.next + "</button>";
      return '<div class="as-sheet-id"><span class="as-av is-md">' + render(p().avatar, "idle", { uid: "sheet-id" }) + "</span><div><b>" + esc(p().name) + "</b><small>" + esc(ASSISTANT_LABEL) + "</small></div></div>" +
        '<nav class="as-srows">' +
        row("look", "Name and look", lookLine(p().avatar)) +
        row("model", "Model", modelName(ctx.models, ctx.model())) +
        row("reach", "Reach", label(LEVELS, s.level) + ": " + (LEVELS.find((l) => l.id === s.level) || LEVELS[2]).line) +
        row("involve", "Involvement", label(INVOLVEMENTS, s.involvement) + (s.quiet ? ", quiet " + s.quiet.from + " to " + s.quiet.to : ", no quiet hours")) +
        row("features", "Features", on.length ? on.join(", ") : "All off") +
        row("start", "Open Fuse on", label(openOn(p().name), s.open_on || "assistant")) +
        "</nav>" +
        '<button type="button" class="as-btn is-soft is-wide" data-setup>Run setup again</button>' +
        '<button type="button" class="as-btn is-ghost is-wide" data-clear>Clear conversation history</button>';
    },
    look: () => '<label class="as-namefield"><span>Name</span><input data-name maxlength="40" autocomplete="off" spellcheck="false" value="' + esc(desiredName) + '"></label><div data-picker></div>',
    model: () => '<p class="as-lede">The model ' + esc(p().name) + " thinks and writes its brief with.</p>" + modelField(ctx.models, ctx.model()),
    reach: () => '<p class="as-lede">What ' + esc(p().name) + " may do outside its own thread.</p>" + levelField(p().settings.level) + projectFields(ctx.projects, p().settings.projects),
    involve: () => '<p class="as-lede">When ' + esc(p().name) + " brings things to you.</p>" + involvementField(p().settings.involvement) + quietField(p().settings.quiet),
    features: () => featuresField(p().settings.features) +
      toggle("debug", "Debug", "Show code, sources and errors in this tab until reload.", ctx.debug()),
    start: () => '<p class="as-lede">Where the Fuse app opens when you launch it.</p>' + openOnField(p().name, p().settings.open_on || "assistant"),
  };
  const TITLES = { root: "Settings", look: "Name and look", model: "Model", reach: "Reach", involve: "Involvement", features: "Features", start: "Open Fuse on" };

  function show(id) {
    flushPending();
    if (id === "look" && pending === 0 && !pendingName) desiredName = p().name;
    current = id;
    title.textContent = TITLES[id];
    backBtn.hidden = id === "root";
    page.innerHTML = pages[id]();
    page.scrollTop = 0;
    if (id === "look") {
      mountPicker(page.querySelector("[data-picker]"), {
        spec: p().avatar,
        onChange: (look) => {
          clearTimeout(lookTimer);
          pendingLook = look;
          lookTimer = setTimeout(flushLook, 350);
        },
      });
    }
    const focus = id === "root" ? page.querySelector(".as-srow") : backBtn;
    focus && focus.focus({ preventScroll: true });
  }

  page.addEventListener("click", async (e) => {
    const clear = e.target.closest("[data-clear]");
    if (clear) {
      if (!await window.fuseConfirm("Permanently clear your conversation with " + p().name + "? This cannot be undone.", { confirmLabel: "Clear history", danger: true, focusYes: false })) return;
      clear.disabled = true;
      try {
        await ctx.api("/assistant/history", { method: "DELETE" });
        location.reload();
      } catch (error) {
        clear.disabled = false;
        status(error.message, true);
      }
      return;
    }
    const go = e.target.closest("[data-go]");
    if (go) return show(go.dataset.go);
    if (e.target.closest("[data-setup]")) {
      close();
      ctx.runSetup();
    }
  });
  page.addEventListener("input", (e) => {
    if (e.target.matches("[data-filter]")) return filterModels(page, e.target.value);
    if (!e.target.matches("[data-name]")) return;
    clearTimeout(nameTimer);
    nameTimer = 0;
    const value = e.target.value.trim();
    pendingName = value && value !== desiredName ? value : null;
    if (!pendingName) return;
    nameTimer = setTimeout(flushName, 600);
  });
  page.addEventListener("change", (e) => {
    if (e.target.name === "debug") return ctx.setDebug(e.target.checked);
    if (e.target.matches("[data-project]")) {
      const fields = [...page.querySelectorAll("[data-project]")];
      const projects = Object.fromEntries(fields.filter((s) => s.value).map((s) => [s.dataset.project, s.value]));
      fields.forEach((s) => s.disabled = true);
      return patch("/assistant/profile", "PATCH", { settings: { projects } }, () => {
        fields.forEach((s) => s.value = p().settings.projects?.[s.dataset.project] || "");
      }).finally(() => fields.forEach((s) => s.disabled = false));
    }
    if (!e.target.matches("input[type=radio], input[type=checkbox], input[type=time]")) return;
    if (e.target.name === "model") return patch("/assistant/profile", "PATCH", { model: e.target.value });
    if (e.target.name === "open_on") return patch("/assistant/profile", "PATCH", { settings: { open_on: e.target.value } });
    const settings = readSettings(page);
    if ((e.target.name === "quiet" || e.target.name === "quiet-from" || e.target.name === "quiet-to") && !("quiet" in settings)) return;
    if (Object.keys(settings).length) patch("/assistant/profile", "PATCH", { settings });
  });
  backBtn.addEventListener("click", () => show("root"));
  dlg.querySelector("[data-close]").addEventListener("click", () => close());
  dlg.addEventListener("click", (e) => {
    if (e.target === dlg) close();
  });
  dlg.addEventListener("cancel", (e) => {
    e.preventDefault();
    if (current !== "root") show("root");
    else close();
  });

  // Drag the grab bar or header down to close (phone sheet).
  let y0 = null;
  let dy = 0;
  const inner = dlg.querySelector(".as-sheet-in");
  dlg.querySelectorAll("[data-grab]").forEach((g) => {
    g.addEventListener("pointerdown", (e) => {
      if (e.target.closest("button") || matchMedia("(min-width: 720px)").matches) return;
      y0 = e.clientY;
      dy = 0;
      inner.style.transition = "none";
      try { g.setPointerCapture(e.pointerId); } catch (_) {}
    });
    g.addEventListener("pointermove", (e) => {
      if (y0 === null) return;
      dy = Math.max(0, e.clientY - y0);
      inner.style.transform = "translateY(" + dy + "px)";
    });
    const up = () => {
      if (y0 === null) return;
      y0 = null;
      inner.style.transition = "";
      inner.style.transform = "";
      if (dy > 90) close();
    };
    g.addEventListener("pointerup", up);
    g.addEventListener("pointercancel", up);
  });

  function close() {
    if (dlg.classList.contains("is-leaving")) return;
    flushPending();
    dlg.classList.add("is-leaving");
    const done = () => {
      dlg.close();
      dlg.remove();
    };
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) done();
    else setTimeout(done, 260);
  }

  dlg.showModal();
  show(pages[start] ? start : "root");
}
