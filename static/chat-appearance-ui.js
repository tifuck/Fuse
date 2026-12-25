/* The Appearance controls, wherever they are (chat's Appearance sheet,
   Settings › Appearance): palette swatches, the backdrop gallery with the
   user's own backdrops, the font grid, sliders and switches. Deferred:
   chat-appearance.js applies the saved look before paint and hands over the
   rest here. */
(() => {
  const core = window.FuseChatAppearanceCore;
  if (!core) return;
  const {
    themes, BACKDROPS, FONTS, CUSTOM_MAX, DEFAULT_FONT, VIEWS, VIEW_META, views, view, chosenView,
    apply, specFor, shownBackdrop, fontFor, customKeys, addStylesheet, ensureFont, dropMissingCustom, wallpapersChanged,
    loadCustomBackdrops, setTheme, setCustom, setBackdrop, setStrength, setView, setComposerPrefs, getComposerPrefs,
  } = core;
  const BACKDROP_GROUPS = { aurora: "Aurora", nature: "Nature", sky: "Sky", water: "Water", space: "Space", abstract: "Abstract", objects: "Objects" };
  const BACKDROP_STYLES = { soft: "Soft", layered: "Layered", line: "Line", dots: "Dots" };
  // Collapsed, the gallery shows two rows: the current pick first.
  const GALLERY_ROWS = 2;
  let backdropFilter = "all";
  let backdropStyle = "all";
  let backdropQuery = "";
  let backdropAll = false;
  const FONT_KINDS = { sans: "Sans", serif: "Serif", mono: "Mono" };
  const FONT_SUBSET = "AaBbCcDdEeFfGgHhIiJjKkLlMmNnOoPpQqRrSsTtUuVvWwXxYyZz0123456789 .,:;'\"!?-()[]{}<>/=+*&#@";
  function ensurePreviewFonts() {
    const families = Object.values(FONTS).filter((font) => !font.bundled)
      .map((font) => "family=" + encodeURIComponent(font.label).replace(/%20/g, "+")).join("&");
    addStylesheet("font:preview", `https://fonts.googleapis.com/css2?${families}&text=${encodeURIComponent(FONT_SUBSET)}&display=swap`);
  }
  let fontFilter = "all";
  let fontHover = "";
  // Chat's sheet builds its backdrop gallery and font grid (and fetches the
  // user's backdrops) the first time it shows, not on every load; Settings
  // shows them at once. The palette swatches are always built: the sheet
  // focuses the current one as it opens.
  let galleries = false;

  function paintSwatches() {
    const themeHost = document.querySelector("[data-chat-theme-swatches]");
    if (themeHost && !themeHost.childElementCount) {
      const entries = [...Object.entries(themes), ["custom", { label: "Custom" }]];
      for (const [id, spec] of entries) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "ap-theme";
        btn.dataset.chatTheme = id;
        btn.setAttribute("aria-pressed", "false");
        // A tiny window drawn in the theme's own colors: bar, prompt, text.
        btn.innerHTML = '<span class="ap-theme-art" aria-hidden="true"><b></b><i></i><i></i><em></em></span>' +
          `<span class="ap-theme-name">${spec.label}</span>`;
        themeHost.append(btn);
      }
    }
    const backHost = galleries ? document.querySelector("[data-chat-backdrop-swatches]") : null;
    if (backHost) ensureGallery(backHost);
    if (backHost && !backHost.childElementCount) {
      for (const id of Object.keys(BACKDROPS).filter((id) => !BACKDROPS[id].custom)) {
        backHost.append(backdropCard(id, BACKDROPS[id]));
      }
      window.FuseBackdrop?.previews(backHost);
      filterBackdrops();
      if (core.customState === "idle") loadCustomBackdrops();
    }
    paintYours(backHost);
  }

  // The user's own backdrops, apart from the built-in gallery.
  function paintYours(backHost) {
    const gallery = backHost?.closest(".ap-gallery");
    if (!gallery) return;
    let shelf = gallery.parentElement.querySelector("[data-chat-yours]");
    if (!shelf) {
      shelf = document.createElement("div");
      shelf.className = "ap-yours";
      shelf.dataset.chatYours = "";
      shelf.innerHTML = '<div class="ap-yours-head"><p class="ap-scope">Your backdrops</p><small class="ap-scope" data-chat-yours-count></small></div>' +
        '<p class="ap-note" data-chat-yours-empty hidden></p><div class="ap-backdrops" data-chat-yours-swatches></div>';
      gallery.after(shelf);
      shelf.addEventListener("click", onBackdropClick);
    }
    const keys = customKeys();
    const host = shelf.querySelector("[data-chat-yours-swatches]");
    if (!host.childElementCount && keys.length) {
      for (const key of keys) host.append(backdropCard(key, BACKDROPS[key]));
      window.FuseBackdrop?.previews(host);
    }
    shelf.querySelector("[data-chat-yours-count]").textContent = keys.length ? `${keys.length} of ${CUSTOM_MAX}` : "";
    const empty = shelf.querySelector("[data-chat-yours-empty]");
    empty.hidden = keys.length > 0 || core.customState === "loading";
    empty.textContent = core.customState === "failed" ? "Your backdrops could not be loaded."
      : `None yet. Ask the model to make you a backdrop; its page has a “Use this” button that saves it here. You can keep ${CUSTOM_MAX} and use any of them in every theme.`;
  }

  function repaintYours() {
    document.querySelector("[data-chat-yours-swatches]")?.replaceChildren();
    paintYours(document.querySelector("[data-chat-backdrop-swatches]"));
  }

  function onBackdropClick(event) {
    const del = event.target.closest("[data-chat-backdrop-delete]");
    if (del) {
      deleteCustomBackdrop(del.dataset.chatBackdropDelete);
      return;
    }
    const btn = event.target.closest("[data-chat-backdrop]");
    if (btn) setBackdrop(btn.dataset.chatBackdrop);
  }

  // The gallery around the cards: category and style chips, a search field, an empty
  // note and "Browse all". Built here so every page with the cards gets it.
  function ensureGallery(host) {
    if (host.parentElement?.classList.contains("ap-gallery")) return;
    const gallery = document.createElement("div");
    gallery.className = "ap-gallery";
    const chips = [["all", "All"], ...Object.entries(BACKDROP_GROUPS)]
      .map(([id, label]) => `<button type="button" data-chat-backdrop-filter="${id}" aria-pressed="${id === backdropFilter}">${label}</button>`).join("");
    const styles = [["all", "Any style"], ...Object.entries(BACKDROP_STYLES)]
      .map(([id, label]) => `<button type="button" data-chat-backdrop-style="${id}" aria-pressed="${id === backdropStyle}">${label}</button>`).join("");
    gallery.innerHTML = '<div class="ap-gallery-bar">' +
      `<div class="ap-filters" role="group" aria-label="Filter backdrops by category" data-chat-backdrop-filters>${chips}</div>` +
      `<div class="ap-filters" role="group" aria-label="Filter backdrops by style" data-chat-backdrop-styles>${styles}</div>` +
      '<input type="search" class="ap-search" data-chat-backdrop-search placeholder="Search backdrops" aria-label="Search backdrops" autocomplete="off" spellcheck="false"></div>' +
      '<p class="ap-note" data-chat-backdrop-empty hidden></p>' +
      '<button type="button" class="ap-more" data-chat-backdrop-more aria-expanded="false" hidden>Browse all</button>';
    host.before(gallery);
    gallery.querySelector(".ap-gallery-bar").after(host);
    gallery.addEventListener("click", (event) => {
      const chip = event.target.closest("[data-chat-backdrop-filter]");
      const style = event.target.closest("[data-chat-backdrop-style]");
      if (chip) {
        backdropFilter = chip.dataset.chatBackdropFilter;
        filterBackdrops();
      } else if (style) {
        backdropStyle = style.dataset.chatBackdropStyle;
        filterBackdrops();
      } else if (event.target.closest("[data-chat-backdrop-more]")) {
        backdropAll = !backdropAll;
        filterBackdrops();
      }
    });
    gallery.querySelector("[data-chat-backdrop-search]").addEventListener("input", (event) => {
      backdropQuery = event.target.value;
      filterBackdrops();
    });
  }

  // Custom names come from the user's documents: text only, never markup.
  function backdropCard(id, spec) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "ap-backdrop";
    btn.dataset.chatBackdrop = id;
    btn.setAttribute("aria-pressed", "false");
    const art = document.createElement("i");
    art.className = "chat-backdrop-preview";
    art.dataset.kind = id;
    if (spec.custom) art.dataset.scheme = spec.scheme;
    art.setAttribute("aria-hidden", "true");
    const name = document.createElement("span");
    name.textContent = spec.label;
    const hint = document.createElement("small");
    hint.textContent = view === "console" ? String(spec.hint || "").replaceAll(" · ", ", ") : spec.hint;
    btn.append(art, name, hint);
    const group = spec.group || "";
    const style = spec.style || "";
    const find = `${spec.label} ${spec.hint} ${BACKDROP_GROUPS[group] || ""} ${BACKDROP_STYLES[style] || ""}`.toLowerCase();
    if (!spec.custom) {
      Object.assign(btn.dataset, { group, style, find });
      return btn;
    }
    const cell = document.createElement("div");
    cell.className = "ap-backdrop-cell";
    Object.assign(cell.dataset, { chatBackdropCell: id, group, find });
    const del = document.createElement("button");
    del.type = "button";
    del.className = "ap-backdrop-del";
    del.dataset.chatBackdropDelete = id;
    del.title = "Delete";
    del.setAttribute("aria-label", `Delete ${spec.label}`);
    del.innerHTML = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M4.5 4.5l7 7M11.5 4.5l-7 7" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';
    cell.append(btn, del);
    return cell;
  }

  function galleryColumns(host) {
    const tracks = getComputedStyle(host).gridTemplateColumns || "";
    return /^[\d.]+px( [\d.]+px)*$/.test(tracks) ? tracks.split(" ").length : 3;
  }

  // Chips and search narrow the cards; with neither, the collapsed gallery
  // shows the current pick and the first few, and "Browse all" the rest.
  function filterBackdrops() {
    const host = document.querySelector("[data-chat-backdrop-swatches]");
    if (!host) return;
    const query = backdropQuery.trim().toLowerCase();
    const narrowed = backdropFilter !== "all" || backdropStyle !== "all" || Boolean(query);
    const current = shownBackdrop();
    const cards = [...host.children];
    const idOf = (el) => el.dataset.chatBackdrop || el.dataset.chatBackdropCell;
    const matches = cards.filter((el) => (backdropFilter === "all" || el.dataset.group === backdropFilter)
      && (backdropStyle === "all" || el.dataset.style === backdropStyle)
      && (!query || el.dataset.find.includes(query)));
    const limit = Math.max(4, galleryColumns(host) * GALLERY_ROWS);
    const collapsed = !narrowed && !backdropAll && matches.length > limit;
    let shown = collapsed ? matches.slice(0, limit) : matches;
    // A current pick further down takes the first slot, so it stays in view.
    const pinned = collapsed && !shown.some((el) => idOf(el) === current) && matches.find((el) => idOf(el) === current);
    if (pinned) shown = [pinned, ...shown.slice(0, limit - 1)];
    const visible = new Set(shown);
    for (const el of cards) {
      el.hidden = !visible.has(el);
      el.style.order = el === pinned ? "-1" : "";
    }
    document.querySelectorAll("[data-chat-backdrop-filter]").forEach((btn) => {
      btn.setAttribute("aria-pressed", String(btn.dataset.chatBackdropFilter === backdropFilter));
    });
    document.querySelectorAll("[data-chat-backdrop-style]").forEach((btn) => {
      btn.setAttribute("aria-pressed", String(btn.dataset.chatBackdropStyle === backdropStyle));
    });
    const more = document.querySelector("[data-chat-backdrop-more]");
    if (more) {
      more.hidden = narrowed || matches.length <= limit;
      more.textContent = backdropAll ? "Show fewer" : `Browse all ${matches.length}`;
      more.setAttribute("aria-expanded", String(backdropAll));
    }
    const empty = document.querySelector("[data-chat-backdrop-empty]");
    if (empty) {
      empty.hidden = matches.length > 0;
      empty.textContent = query ? `No backdrop matches “${backdropQuery.trim()}”.` : "No backdrops here.";
    }
  }

  function repaintBackdrops() {
    const backHost = document.querySelector("[data-chat-backdrop-swatches]");
    if (backHost && backHost.childElementCount) {
      backHost.replaceChildren();
      paintSwatches();
    }
  }

  function ago(iso) {
    const mins = Math.max(0, (Date.now() - Date.parse(iso)) / 60000);
    if (!Number.isFinite(mins)) return "";
    if (mins < 60) return mins < 2 ? "just now" : `${Math.round(mins)} min ago`;
    if (mins < 1440) return `${Math.round(mins / 60)} h ago`;
    const days = Math.round(mins / 1440);
    return days === 1 ? "yesterday" : `${days} days ago`;
  }

  // A full shelf: the user picks which backdrop the new one replaces (the
  // oldest is preselected). Resolves its id, or null when cancelled.
  function chooseReplacement(name) {
    const keys = customKeys();
    if (!keys.length || !document.body || typeof HTMLDialogElement !== "function") return Promise.resolve(null);
    const dialog = document.createElement("dialog");
    dialog.className = "modal ap-replace";
    dialog.setAttribute("aria-labelledby", "ap-replace-title");
    dialog.innerHTML = '<div class="modal-shell"><h2 id="ap-replace-title">Replace one of your backdrops</h2><p class="aside"></p>' +
      '<fieldset class="ap-replace-list"><legend class="visually-hidden">Backdrop to replace</legend></fieldset>' +
      '<div class="modal-actions"><button type="button" class="btn sm ghost" data-replace-no>Cancel</button>' +
      '<button type="button" class="btn sm" data-replace-yes></button></div></div>';
    dialog.querySelector(".aside").textContent =
      `You can keep ${CUSTOM_MAX} backdrops. Choose one to make room for “${name}”; the oldest is selected.`;
    const list = dialog.querySelector(".ap-replace-list");
    const yes = dialog.querySelector("[data-replace-yes]");
    const label = (key) => { yes.textContent = `Replace “${BACKDROPS[key].label}”`; };
    keys.forEach((key, index) => {
      const spec = BACKDROPS[key];
      const row = document.createElement("label");
      row.className = "ap-replace-item";
      const radio = document.createElement("input");
      Object.assign(radio, { type: "radio", name: "ap-replace", value: key, checked: index === keys.length - 1 });
      radio.addEventListener("change", () => label(key));
      const art = document.createElement("i");
      art.className = "chat-backdrop-preview";
      Object.assign(art.dataset, { kind: key, scheme: spec.scheme });
      art.setAttribute("aria-hidden", "true");
      const text = document.createElement("span");
      const title = document.createElement("strong");
      title.textContent = spec.label;
      const meta = document.createElement("small");
      const uses = VIEWS.filter((id) => views[id].backdrop === key).map((id) => VIEW_META[id].label || id);
      meta.textContent = [`Added ${ago(spec.created)}`, uses.length ? `In use: ${uses.join(", ")}` : ""].filter(Boolean).join(view === "console" ? " / " : " · ");
      text.append(title, meta);
      row.append(radio, art, text);
      list.append(row);
    });
    label(keys[keys.length - 1]);
    document.body.append(dialog);
    window.FuseBackdrop?.previews(list);
    return new Promise((resolve) => {
      const finish = (value) => {
        if (dialog.open) dialog.close();
        dialog.remove();
        resolve(value);
      };
      yes.addEventListener("click", () => finish(list.querySelector("input:checked")?.value.slice(2) || null));
      dialog.querySelector("[data-replace-no]").addEventListener("click", () => finish(null));
      dialog.addEventListener("cancel", (event) => { event.preventDefault(); finish(null); });
      dialog.showModal();
      list.querySelector("input:checked")?.focus();
    });
  }

  async function deleteCustomBackdrop(key) {
    const spec = BACKDROPS[key];
    if (!spec || !spec.custom) return;
    const ok = await window.fuseConfirm?.(`Delete the backdrop “${spec.label}”? Any theme using it goes back to None.`, { confirmLabel: "Delete", danger: true });
    if (!ok) return;
    try {
      const token = document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";
      const res = await fetch("/api/backdrops/" + encodeURIComponent(key.slice(2)), {
        method: "DELETE",
        credentials: "same-origin",
        headers: { "X-CSRF-Token": token },
      });
      if (!res.ok && res.status !== 404) {
        const data = await res.json().catch(() => ({}));
        throw new Error(typeof data.detail === "string" ? data.detail : `Request failed (${res.status})`);
      }
    } catch (error) {
      window.fuseUI?.toast?.({ kind: "err", title: "Could not delete the backdrop", msg: String(error?.message || error) });
      return;
    }
    delete BACKDROPS[key];
    repaintYours();
    dropMissingCustom(key);
    apply();
    syncSwatches();
    wallpapersChanged();
  }

  function paintFonts() {
    const grid = document.querySelector("[data-chat-font-grid]");
    if (!grid) return;
    if (!grid.childElementCount) {
      const card = (id, name, kind, stack) =>
        `<button type="button" class="ap-font" role="radio" aria-checked="false" data-font-id="${id}" data-font-kind="${kind}" style="--ap-face: ${stack.replace(/"/g, "&quot;")}">` +
        `<span class="ap-font-glyph" aria-hidden="true">Ag</span><span class="ap-font-name">${name}</span><small>${FONT_KINDS[kind] || kind}</small></button>`;
      grid.innerHTML = card("", "Default", "default", "inherit") +
        Object.entries(FONTS).map(([id, font]) => card(id, font.label, font.kind, font.stack)).join("");
    }
    const fallback = FONTS[DEFAULT_FONT];
    const selected = core.selectedFont || "";
    grid.querySelectorAll(".ap-font").forEach((btn) => {
      const id = btn.dataset.fontId;
      if (!id) {
        btn.style.setProperty("--ap-face", fallback.stack);
        btn.querySelector("small").textContent = fallback.label;
      }
      const on = id === selected;
      btn.setAttribute("aria-checked", String(on));
      btn.tabIndex = on ? 0 : -1;
      btn.hidden = fontFilter !== "all" && id !== "" && btn.dataset.fontKind !== fontFilter;
    });
    document.querySelectorAll("[data-chat-font-filter]").forEach((btn) => {
      btn.setAttribute("aria-pressed", String(btn.dataset.chatFontFilter === fontFilter));
    });
    const sample = document.querySelector("[data-chat-font-sample]");
    if (sample) {
      const shown = fontHover !== "" && fontHover != null ? fontHover : fontFor();
      const font = FONTS[shown] || fallback;
      sample.style.fontFamily = font.stack;
      sample.dataset.fontLabel = font.label;
    }
  }

  function syncSwatches() {
    const { theme, custom, strength } = core;
    document.querySelectorAll("[data-chat-theme-swatches] [data-chat-theme]").forEach((btn) => {
      const id = btn.dataset.chatTheme;
      const spec = specFor(id);
      for (const key of ["ink", "panel", "raise", "mist", "mute", "line", "brass"]) {
        btn.style.setProperty(`--t-${key}`, spec[key]);
      }
      btn.setAttribute("aria-pressed", String(id === theme));
      btn.classList.toggle("is-on", id === theme);
    });
    document.querySelectorAll("[data-chat-backdrop-swatches] [data-chat-backdrop], [data-chat-yours-swatches] [data-chat-backdrop]").forEach((btn) => {
      const id = btn.dataset.chatBackdrop;
      btn.setAttribute("aria-pressed", String(id === shownBackdrop()));
      btn.classList.toggle("is-on", id === shownBackdrop());
    });
    filterBackdrops();
    document.querySelectorAll("[data-chat-view-choice]").forEach((btn) => {
      btn.setAttribute("aria-pressed", String(btn.dataset.chatViewChoice === chosenView));
    });
    const customBox = document.querySelector("[data-chat-custom]");
    if (customBox) customBox.hidden = theme !== "custom";
    const ink = document.querySelector("[data-chat-custom-ink]");
    const brass = document.querySelector("[data-chat-custom-brass]");
    if (ink) ink.value = custom.ink;
    if (brass) brass.value = custom.brass;
    const strengthRange = document.querySelector("[data-chat-backdrop-strength]");
    const strengthOut = document.querySelector("[data-chat-backdrop-strength-value]");
    const strengthWrap = document.querySelector("[data-chat-backdrop-strength-wrap]");
    if (strengthRange) strengthRange.value = String(strength);
    if (strengthOut) strengthOut.textContent = `${strength}%`;
    if (strengthWrap) strengthWrap.hidden = shownBackdrop() === "none";
    document.querySelectorAll("[data-appearance-scope]").forEach((el) => {
      el.textContent = `Saved for this layout (${VIEW_META[view].label || view}).`;
    });
  }

  function syncUi() {
    galleries ||= !document.querySelector("[data-view-menu]")?.hidden;
    paintSwatches();
    const range = document.querySelector("[data-chat-size]");
    if (range) range.value = String(core.textScale);
    const out = document.querySelector("[data-chat-size-value]");
    if (out) out.textContent = `${core.textScale}%`;
    if (galleries) paintFonts();
    const prefs = getComposerPrefs();
    document.querySelectorAll("[data-composer-pref]").forEach((el) => {
      const key = el.getAttribute("data-composer-pref");
      if (key && Object.prototype.hasOwnProperty.call(prefs, key)) el.checked = prefs[key];
    });
    syncSwatches();
  }

  core.mount({ syncUi, syncSwatches, repaintYours, repaintBackdrops, chooseReplacement });

  document.addEventListener("DOMContentLoaded", () => {
    // Bind wherever the controls are: chat's Appearance sheet or Settings ›
    // Appearance. Other pages only apply the saved look.
    const root = document.querySelector("[data-chat], [data-chat-theme-swatches]");
    const sizeRange = document.querySelector("[data-chat-size]");
    const fontGrid = document.querySelector("[data-chat-font-grid]");
    if (!root) return;
    document.querySelector("[data-chat-theme-swatches]")?.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-chat-theme]");
      if (!btn) return;
      setTheme(btn.dataset.chatTheme);
    });
    document.querySelectorAll("[data-chat-view-choice]").forEach((btn) => {
      btn.addEventListener("click", () => setView(btn.dataset.chatViewChoice));
    });
    const backHost = document.querySelector("[data-chat-backdrop-swatches]");
    backHost?.addEventListener("click", onBackdropClick);
    // The collapsed gallery holds two rows, however many columns fit.
    if (backHost && typeof ResizeObserver === "function") {
      let columns = 0;
      new ResizeObserver(() => {
        const next = galleryColumns(backHost);
        if (next !== columns) {
          columns = next;
          filterBackdrops();
        }
      }).observe(backHost);
    }
    // A color picker or the size slider can fire input faster than frames,
    // and each apply restyles the page: one runs a frame, with the last value.
    const perFrame = (fn) => {
      let frame = 0;
      let value;
      return (next) => {
        value = next;
        frame ||= requestAnimationFrame(() => {
          frame = 0;
          fn(value);
        });
      };
    };
    const inkInput = perFrame((ink) => setCustom({ ink, brass: core.custom.brass }));
    const brassInput = perFrame((brass) => setCustom({ ink: core.custom.ink, brass }));
    const sizeInput = perFrame((size) => window.FuseChatAppearance.setSize(size));
    document.querySelector("[data-chat-custom-ink]")?.addEventListener("input", (event) => {
      inkInput(event.target.value);
    });
    document.querySelector("[data-chat-custom-brass]")?.addEventListener("input", (event) => {
      brassInput(event.target.value);
    });
    document.querySelector("[data-chat-backdrop-strength]")?.addEventListener("input", (event) => {
      setStrength(event.target.value);
    });
    sizeRange?.addEventListener("input", () => {
      sizeInput(sizeRange.value);
    });
    document.querySelectorAll("[data-size-step]").forEach((btn) => {
      btn.addEventListener("click", () => {
        window.FuseChatAppearance.setSize(core.textScale + Number(btn.getAttribute("data-size-step")) * 5);
      });
    });
    // Picking loads the full face; hovering or focusing a card previews it
    // in the sample line without committing.
    fontGrid?.addEventListener("click", (event) => {
      const btn = event.target.closest(".ap-font");
      if (!btn) return;
      fontHover = "";
      window.FuseChatAppearance.setFont(btn.dataset.fontId || null);
    });
    const preview = (event) => {
      const btn = event.target.closest?.(".ap-font");
      const next = btn ? btn.dataset.fontId || DEFAULT_FONT : "";
      if (next === fontHover) return;
      fontHover = next;
      if (next) ensureFont(next);
      paintFonts();
    };
    fontGrid?.addEventListener("pointerover", preview);
    fontGrid?.addEventListener("focusin", preview);
    fontGrid?.addEventListener("pointerleave", () => { fontHover = ""; paintFonts(); });
    fontGrid?.addEventListener("focusout", (event) => {
      if (!fontGrid.contains(event.relatedTarget)) { fontHover = ""; paintFonts(); }
    });
    fontGrid?.addEventListener("keydown", (event) => {
      const keys = { ArrowRight: 1, ArrowDown: 1, ArrowLeft: -1, ArrowUp: -1 };
      if (!(event.key in keys)) return;
      const cards = [...fontGrid.querySelectorAll(".ap-font:not([hidden])")];
      const at = cards.indexOf(document.activeElement);
      if (at < 0) return;
      event.preventDefault();
      const next = cards[(at + keys[event.key] + cards.length) % cards.length];
      next.focus();
      next.click();
    });
    document.querySelector("[data-chat-font-filters]")?.addEventListener("click", (event) => {
      const btn = event.target.closest("[data-chat-font-filter]");
      if (!btn) return;
      fontFilter = btn.dataset.chatFontFilter;
      paintFonts();
    });
    // Card faces load, and the galleries are built, only once the window is
    // first opened.
    const menu = document.querySelector("[data-view-menu]");
    if (menu) {
      if (!menu.hidden) {
        ensurePreviewFonts();
      } else {
        const loadOnOpen = new MutationObserver(() => {
          if (menu.hidden) return;
          ensurePreviewFonts();
          if (!galleries) syncUi();
          loadOnOpen.disconnect();
        });
        loadOnOpen.observe(menu, { attributes: true, attributeFilter: ["hidden"] });
      }
    }
    document.querySelectorAll("[data-composer-pref]").forEach((el) => {
      el.addEventListener("change", () => {
        const key = el.getAttribute("data-composer-pref");
        if (!key) return;
        setComposerPrefs({ [key]: el.checked });
      });
    });
    syncUi();
  });
})();
