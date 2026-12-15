function csrfToken() {
  const el = document.querySelector('meta[name="csrf-token"]');
  return (el && el.getAttribute("content")) || "";
}

window.fuseConfirm = function fuseConfirm(message, opts) {
  const options = opts && typeof opts === "object" ? opts : {};
  const dialog = document.querySelector("dialog.modal[data-confirm]");
  const text = dialog && dialog.querySelector("[data-confirm-text]");
  const yes = dialog && dialog.querySelector("[data-confirm-yes]");
  const no = dialog && dialog.querySelector("[data-confirm-no]");
  if (!dialog || !text || !yes || !no || typeof dialog.showModal !== "function") {
    return Promise.resolve(window.confirm(message || "Are you sure?"));
  }
  if (dialog._fuseConfirmBusy) return Promise.resolve(false);
  // options.media: a node shown above the question (what a choice looks like).
  // options.focusYes: false for a confirm a page in a frame asked for: focus
  // starts on Cancel, so the user's next Enter cannot accept it.
  const media = dialog.querySelector("[data-confirm-media]");
  dialog._fuseConfirmBusy = new Promise((resolve) => {
    const label = options.confirmLabel || "Confirm";
    const previous = yes.textContent;
    let settled = false;
    text.textContent = message || "Are you sure?";
    if (media) {
      media.replaceChildren(...(options.media instanceof Node ? [options.media] : []));
      media.hidden = !(options.media instanceof Node);
    }
    yes.textContent = label;
    yes.classList.toggle("danger", Boolean(options.danger));
    const finish = (ok) => {
      if (settled) return;
      settled = true;
      yes.removeEventListener("click", onYes);
      no.removeEventListener("click", onNo);
      dialog.removeEventListener("cancel", onCancel);
      dialog.removeEventListener("click", onBackdrop);
      dialog.removeEventListener("close", onClose);
      yes.textContent = previous;
      yes.classList.remove("danger");
      if (media) {
        media.replaceChildren();
        media.hidden = true;
      }
      dialog._fuseConfirmBusy = null;
      if (dialog.open) dialog.close();
      resolve(Boolean(ok));
    };
    const onYes = (event) => {
      event.preventDefault();
      finish(true);
    };
    const onNo = (event) => {
      event.preventDefault();
      finish(false);
    };
    const onCancel = (event) => {
      event.preventDefault();
      finish(false);
    };
    const onBackdrop = (event) => {
      if (event.target === dialog) finish(false);
    };
    const onClose = () => finish(false);
    yes.addEventListener("click", onYes);
    no.addEventListener("click", onNo);
    dialog.addEventListener("cancel", onCancel);
    dialog.addEventListener("click", onBackdrop);
    dialog.addEventListener("close", onClose, { once: true });
    if (!dialog.open) dialog.showModal();
    (options.focusYes === false ? no : yes).focus();
  });
  return dialog._fuseConfirmBusy;
};
function fuseConfirm(message, opts) {
  return window.fuseConfirm(message, opts);
}

// The same dialog with several answers ({label, value, danger}) in place of
// Cancel/Confirm, and a corner X. Resolves the chosen value, or null when it
// is closed (X, Esc, backdrop).
window.fuseChoose = function fuseChoose(message, choices) {
  const dialog = document.querySelector("dialog.modal[data-confirm]");
  const text = dialog && dialog.querySelector("[data-confirm-text]");
  const actions = dialog && dialog.querySelector(".modal-actions");
  const close = dialog && dialog.querySelector("[data-confirm-x]");
  if (!dialog || !text || !actions || !close || typeof dialog.showModal !== "function" || dialog._fuseConfirmBusy) {
    return Promise.resolve(null);
  }
  const standard = [...actions.children];
  dialog._fuseConfirmBusy = new Promise((resolve) => {
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      dialog.removeEventListener("cancel", onCancel);
      dialog.removeEventListener("click", onClick);
      dialog.removeEventListener("close", onClose);
      actions.replaceChildren(...standard);
      close.hidden = true;
      dialog._fuseConfirmBusy = null;
      if (dialog.open) dialog.close();
      resolve(value);
    };
    const onCancel = (event) => {
      event.preventDefault();
      finish(null);
    };
    const onClick = (event) => {
      const pick = event.target.closest("[data-choice]");
      if (pick) finish(choices[Number(pick.dataset.choice)].value);
      else if (event.target === dialog || event.target.closest("[data-confirm-x]")) finish(null);
    };
    const onClose = () => finish(null);
    text.textContent = message;
    actions.replaceChildren(...choices.map((choice, index) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = choice.danger ? "btn sm danger" : "btn sm";
      button.dataset.choice = String(index);
      button.textContent = choice.label;
      return button;
    }));
    close.hidden = false;
    dialog.addEventListener("cancel", onCancel);
    dialog.addEventListener("click", onClick);
    dialog.addEventListener("close", onClose, { once: true });
    if (!dialog.open) dialog.showModal();
    actions.querySelector("button").focus();
  });
  return dialog._fuseConfirmBusy;
};

// Whether a message from an artifact frame comes from the user's own click or
// key inside it: this page's activation is live (a gesture in a frame activates
// this page too), the frame holds focus, and this page itself had no press or
// key for as long as an activation lasts. A page in a frame can focus itself
// at any time, so an activation from a gesture out here must not count.
const FRAME_GESTURE_MS = 5000;
let pageGestureAt = -Infinity;
for (const type of ["pointerdown", "pointerup", "keydown"]) {
  window.addEventListener(type, (event) => {
    if (event.isTrusted) pageGestureAt = performance.now();
  }, true);
}
window.fuseFrameGesture = function fuseFrameGesture(frame) {
  return Boolean(frame) && navigator.userActivation?.isActive === true && document.activeElement === frame
    && performance.now() - pageGestureAt >= FRAME_GESTURE_MS;
};

// Screen-reader announcements through the page's two standing live regions
// (base.html). Clearing first lets a repeated message be read again.
window.fuseAnnounce = function fuseAnnounce(text, assertive) {
  const el = document.querySelector(assertive ? "[data-announce-alert]" : "[data-announce]");
  if (!el) return;
  el.textContent = "";
  window.setTimeout(() => { el.textContent = text || ""; }, 50);
};

// Model lists on Sources, one per provider: each row turns one model on or
// off for this user, a group switch or All on/off sets every model of the
// group (rows stay editable after), all through data-prefs
// (/sources/models/<provider>). A list with data-endpoint (OpenRouter,
// NanoGPT, Experiential Labs) opens a provider drawer per row; a scope with
// [data-or-settings] has provider routing (order, precision floor, privacy)
// saved to that URL.
const ORDER_TEXT = {
  "": (who) => `${who} weighs price, speed and uptime`,
  price: () => "Cheapest provider first",
  throughput: () => "Fastest provider first",
  latency: () => "Quickest-to-start provider first",
  quality: () => "Highest precision first, then cheapest",
};
const ORDER_NOTE = {
  "": (who) => `Listed by price; ${who} weighs price, speed and uptime per request.`,
  price: () => "In the order your requests try them: cheapest first.",
  throughput: () => "In the order your requests try them: fastest first.",
  latency: () => "In the order your requests try them: quickest to start first.",
  quality: () => "In the order your requests try them: highest precision, healthy, then cheapest.",
};

document.querySelectorAll("[data-or-models]").forEach(function modelListSettings(root) {
  const scope = root.closest("[data-or-scope]") || root;
  const base = root.dataset.endpoint || "/sources/openrouter";
  const prefs = root.dataset.prefs;
  const label = root.dataset.label || "OpenRouter";
  const settings = scope.querySelector("[data-or-settings]");
  const tpl = scope.querySelector("[data-or-drawer-tpl]");
  const list = root.querySelector("[data-or-list]");
  const filter = root.querySelector("[data-or-filter]");
  const count = root.querySelector("[data-or-count]");
  const empty = root.querySelector("[data-or-empty]");
  const summary = scope.querySelector("[data-ml-summary]");
  const rows = Array.from(list.querySelectorAll("[data-or-row]"));
  let view = "all";

  function say(text, bad) {
    window.fuseUI.toast({ key: "model-list:" + (prefs || base), kind: bad ? "err" : "idle", title: label, msg: text });
  }

  async function send(method, url, body) {
    const r = await fetch(url, {
      method,
      credentials: "same-origin",
      headers: body ? { "Content-Type": "application/json", "X-CSRF-Token": csrfToken() } : {},
      body: body ? JSON.stringify(body) : undefined,
    });
    let data = {};
    try { data = await r.json(); } catch (_) { /* non-JSON error page */ }
    if (!r.ok) throw new Error(data.error || `Request failed (${r.status})`);
    return data;
  }

  function isOn(row) { return row.classList.contains("is-on"); }

  function refresh() {
    const needle = (filter.value || "").trim().toLowerCase();
    let shown = 0;
    let on = 0;
    rows.forEach((row) => {
      if (isOn(row)) on += 1;
      const text = row.dataset.id + " " + row.querySelector(".or-row-name").textContent.toLowerCase();
      const match =
        (!needle || text.toLowerCase().includes(needle)) &&
        (view === "all" ||
          (view === "on" && isOn(row)) ||
          (view === "off" && !isOn(row)) ||
          (view === "pinned" && Number(row.dataset.pinned) > 0) ||
          (view === "free" && row.dataset.free === "1") ||
          (view === "paid" && row.dataset.free === "0"));
      row.hidden = !match;
      if (match) shown += 1;
    });
    count.textContent = shown === rows.length ? `${on} of ${rows.length} on` : `${on} of ${rows.length} on, ${shown} shown`;
    if (summary) summary.textContent = `${on} of ${rows.length} on`;
    empty.hidden = shown > 0;
  }

  function setRow(row, on) {
    row.querySelector("[data-or-model]").checked = on;
    row.classList.toggle("is-on", on);
  }

  function closeOpenDrawers() {
    rows.forEach((row) => { if (row.classList.contains("is-open")) closeDrawer(row); });
  }

  // Routing: account settings, not model choices. Switches send their
  // state; the choice buttons send their value ("" is the provider's default).
  if (settings && !settings.dataset.orBound) {
    settings.dataset.orBound = "1";
    const url = settings.dataset.orSettings;
    const who = settings.dataset.label || label;
    const rule = settings.querySelector("[data-or-rule]");
    const unknownRow = settings.querySelector("[data-or-unknown]");
    const controls = () => Array.from(settings.querySelectorAll("[data-or-setting]"));
    const read = () => {
      const state = {};
      controls().forEach((el) => {
        if (el.type === "checkbox") state[el.dataset.orSetting] = el.checked;
        else if (el.getAttribute("aria-pressed") === "true") state[el.dataset.orSetting] = el.value;
      });
      return state;
    };
    const describe = (state) => {
      const parts = [(ORDER_TEXT[state.sort || ""] || ORDER_TEXT[""])(who) + "."];
      if (state.min_precision) {
        const floor = state.min_precision === "fp16" ? "Only 16-bit weights" : "Only FP8 or better";
        parts.push(floor + (state.precision_unknown ? ", or unpublished." : "."));
      }
      if (state.zdr) parts.push("Zero data retention only.");
      else if (state.data_collection_deny) parts.push("Skips providers that may keep prompts.");
      return parts.join(" ");
    };
    const show = (state) => {
      controls().forEach((el) => {
        const key = el.dataset.orSetting;
        if (!(key in state)) return;
        if (el.type === "checkbox") {
          el.checked = Boolean(state[key]);
        } else {
          const on = (state[key] || "") === el.value;
          el.classList.toggle("on", on);
          el.setAttribute("aria-pressed", on ? "true" : "false");
        }
      });
      if (unknownRow) unknownRow.hidden = !state.min_precision;
      if (rule) rule.textContent = describe(state);
    };
    let saved = read();
    show(saved);
    async function save(key, want) {
      show({ ...saved, [key]: want });
      controls().forEach((el) => { el.disabled = true; });
      try {
        saved = { ...saved, ...(await send("POST", url, { [key]: want })) };
        say("Routing saved");
        if (key === "sort" || key === "min_precision" || key === "precision_unknown") closeOpenDrawers();
      } catch (err) {
        say(err.message, true);
      } finally {
        controls().forEach((el) => { el.disabled = false; });
        show(saved);
      }
    }
    settings.addEventListener("change", (event) => {
      const box = event.target.closest('input[type="checkbox"][data-or-setting]');
      if (box) save(box.dataset.orSetting, box.checked);
    });
    settings.addEventListener("click", (event) => {
      const btn = event.target.closest("button[data-or-setting]");
      if (btn && btn.getAttribute("aria-pressed") !== "true") save(btn.dataset.orSetting, btn.value);
    });
  }

  // A group switch: every model of the group follows it.
  scope.querySelectorAll("[data-ml-group]").forEach((box) => {
    box.addEventListener("change", async () => {
      const group = box.dataset.mlGroup;
      const want = box.checked;
      box.disabled = true;
      try {
        await send("POST", prefs, { group, on: want });
        rows.forEach((row) => { if (row.dataset.group === group) setRow(row, want); });
        say(want ? "Every model in the group is on" : "Every model in the group is off");
      } catch (err) {
        box.checked = !want;
        say(err.message, true);
      } finally {
        box.disabled = false;
        refresh();
      }
    });
  });

  root.querySelectorAll("[data-ml-all]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const want = btn.dataset.mlAll === "1";
      btn.disabled = true;
      try {
        await send("POST", prefs, { all: want });
        rows.forEach((row) => setRow(row, want));
        scope.querySelectorAll("[data-ml-group]").forEach((box) => { box.checked = want; });
        say(want ? "Every model is on" : "Every model is off");
      } catch (err) {
        say(err.message, true);
      } finally {
        btn.disabled = false;
        refresh();
      }
    });
  });

  list.addEventListener("change", async (event) => {
    const box = event.target.closest("[data-or-model]");
    if (!box || box.disabled) return;
    const row = box.closest("[data-or-row]");
    const want = box.checked;
    box.disabled = true;
    row.classList.toggle("is-on", want);
    refresh();
    try {
      const data = await send("POST", prefs, { model: row.dataset.model || row.dataset.id, on: want });
      setRow(row, data.on);
      say(data.on ? "Added to your model picker" : "Removed from your model picker");
    } catch (err) {
      setRow(row, !want);
      say(err.message, true);
    } finally {
      box.disabled = false;
    }
    refresh();
  });

  function money(v) {
    if (v === null || v === undefined) return "—";
    if (v === 0) return "Free";
    return "$" + (v < 0.1 ? v.toPrecision(2) : Number(v.toFixed(2)).toString());
  }

  function tokens(n) {
    if (!n) return "—";
    const k = Math.round(n / 1000);
    return k >= 1000 ? `${+(n / 1000000).toFixed(1)}M` : `${k}K`;
  }

  function closeDrawer(row) {
    if (!row.querySelector("[data-or-providers]")) return;
    const drawer = row.querySelector("[data-or-drawer]");
    if (drawer) drawer.remove();
    row.classList.remove("is-open");
    row.querySelector("[data-or-providers]").setAttribute("aria-expanded", "false");
  }

  function setPinned(row, n) {
    row.dataset.pinned = String(n);
    row.querySelector("[data-or-pin-label]").textContent = n ? `${n} pinned` : "Providers";
  }

  async function openDrawer(row) {
    rows.forEach((other) => { if (other !== row && other.classList.contains("is-open")) closeDrawer(other); });
    const drawer = tpl.content.firstElementChild.cloneNode(true);
    row.appendChild(drawer);
    row.classList.add("is-open");
    row.querySelector("[data-or-providers]").setAttribute("aria-expanded", "true");
    const title = drawer.querySelector("[data-or-drawer-title]");
    const order = drawer.querySelector("[data-or-drawer-order]");
    const note = drawer.querySelector("[data-or-drawer-note]");
    const table = drawer.querySelector("table");
    const body = table.querySelector("tbody");
    const actions = drawer.querySelector(".or-drawer-actions");
    const hint = drawer.querySelector("[data-or-hint]");
    title.textContent = "Providers for " + row.querySelector(".or-row-name").textContent;
    let data;
    try {
      data = await send("GET", base + "/providers?model=" + encodeURIComponent(row.dataset.id));
    } catch (err) {
      note.textContent = err.message;
      note.classList.add("bad");
      return;
    }
    if (!row.contains(drawer)) return;
    const providers = data.providers || [];
    if (!providers.length) {
      note.textContent = `${label} lists no providers you can choose for this model.`;
      return;
    }
    const ranked = "sort" in data;
    order.textContent = ranked ? (ORDER_NOTE[data.sort || ""] || ORDER_NOTE[""])(label) : "Cheapest first.";
    const chosen = new Set(data.selected || []);
    const stale = [...chosen].filter((slug) => !providers.some((p) => p.slug === slug));
    const below = new Set(providers.filter((p) => p.below_floor).map((p) => p.slug));
    note.textContent = chosen.size
      ? "Requests for this model go only to the checked providers."
      : "Any provider can serve this model. Check providers to allow only those.";
    if (stale.length) note.textContent += ` No longer listed: ${stale.join(", ")}.`;
    const has = (key) => providers.some((p) => p[key] !== null && p[key] !== undefined && p[key] !== "");
    table.classList.toggle("no-cache", !has("cache_read"));
    table.classList.toggle("no-ctx", !has("context"));
    table.classList.toggle("no-speed", !has("throughput"));
    table.classList.toggle("no-wait", !has("latency"));
    providers.forEach((p) => {
      const tr = document.createElement("tr");
      tr.dataset.slug = p.slug;
      if (!p.up) tr.classList.add("down");
      if (p.below_floor) tr.classList.add("is-below");
      // Provider fields come from the provider's API: build with text nodes only.
      const cell = (text, cls, key) => {
        const td = document.createElement("td");
        if (cls) td.className = cls;
        if (key) td.dataset.k = key;
        if (text !== undefined) td.textContent = text;
        tr.appendChild(td);
        return td;
      };
      const tag = (parent, text, cls, tip) => {
        const s = document.createElement("span");
        s.className = "or-tag" + (cls ? " " + cls : "");
        s.textContent = text;
        if (tip) s.title = tip;
        parent.appendChild(s);
      };
      const box = document.createElement("input");
      box.type = "checkbox";
      box.value = p.slug;
      box.checked = chosen.has(p.slug);
      box.setAttribute("aria-label", "Allow " + p.name);
      cell(undefined, "or-prov-check").appendChild(box);
      const nameTd = cell(undefined, "or-prov-name");
      const nameCell = document.createElement("span");
      nameCell.className = "or-prov-label";
      nameTd.appendChild(nameCell);
      if (p.privacy_url && /^https:\/\//.test(p.privacy_url)) {
        const a = document.createElement("a");
        a.href = p.privacy_url;
        a.target = "_blank";
        a.rel = "noopener noreferrer";
        a.textContent = p.name;
        a.title = "Privacy policy";
        nameCell.appendChild(a);
      } else {
        nameCell.textContent = p.name;
      }
      const tags = document.createElement("span");
      tags.className = "or-tags";
      nameTd.appendChild(tags);
      const quants = p.quantizations && p.quantizations.length ? p.quantizations : p.quantization ? [p.quantization] : [];
      if (quants.length) tag(tags, quants.join(" / ").toUpperCase(), p.below_floor ? "bad" : "", p.below_floor ? "Below your precision floor: skipped" : "Precision this provider serves");
      else if ("min_precision" in data) tag(tags, "Precision unpublished", p.below_floor ? "bad" : "quiet");
      if ((p.variants || []).length > 1) tag(tags, p.variants.length + " endpoints", "quiet");
      if (p.verified === "failed") tag(tags, "Failed model check", "bad", "NanoGPT's tokenizer check suggests this provider serves a different model");
      else if (p.verified === "passed") tag(tags, "Verified", "ok", "Passed NanoGPT's tokenizer check");
      if (!p.up) tag(tags, "Down", "bad");
      const num = (v) => v !== null && v !== undefined;
      cell(money(p.input), "num", "In");
      cell(money(p.output), "num", "Out");
      cell(money(p.cache_read), "num or-c-cache", "Cache");
      cell(tokens(p.context), "num or-c-ctx", "Context");
      cell(num(p.throughput) ? Math.round(p.throughput) + " tok/s" : "—", "num or-c-speed", "Speed");
      cell(num(p.latency) ? p.latency + " s" : "—", "num or-c-wait", "First token");
      cell(num(p.uptime) ? p.uptime + "%" : "—", "num", "Uptime");
      tr.addEventListener("click", (event) => {
        if (event.target === box || event.target.closest("a")) return;
        box.checked = !box.checked;
        box.dispatchEvent(new Event("change", { bubbles: true }));
      });
      body.appendChild(tr);
    });
    function checked() {
      return Array.from(body.querySelectorAll("input:checked")).map((el) => el.value);
    }
    // Under a ranked order, the provider a request tries first: the first
    // row that is up, clears the floor and is among the checked ones.
    function markFirst(picked) {
      body.querySelectorAll(".or-first").forEach((el) => el.remove());
      if (!data.sort) return;
      const first = Array.from(body.rows).find((tr) =>
        !tr.classList.contains("down") && !tr.classList.contains("is-below") && (!picked.length || picked.includes(tr.dataset.slug)));
      if (!first) return;
      const s = document.createElement("span");
      s.className = "or-tag or-first";
      s.textContent = "Tried first";
      first.querySelector(".or-tags").prepend(s);
    }
    function sync() {
      const picked = checked();
      const n = picked.length;
      const low = picked.filter((slug) => below.has(slug)).length;
      hint.textContent = n ? `Only ${n} provider${n === 1 ? "" : "s"} will be used.` : "None checked: any provider can serve it.";
      if (low === n && n) hint.textContent += " All of them are below your precision floor, so this model would find no provider.";
      else if (low) hint.textContent += ` ${low} of them ${low === 1 ? "is" : "are"} below your precision floor and will be skipped.`;
      hint.classList.toggle("bad", n > 0 && low === n);
      markFirst(picked);
    }
    body.addEventListener("change", sync);
    table.hidden = false;
    actions.hidden = false;
    sync();
    async function save(slugs) {
      const buttons = actions.querySelectorAll("button");
      buttons.forEach((b) => { b.disabled = true; });
      try {
        const res = await send("POST", base + "/providers", { model: row.dataset.id, providers: slugs });
        setPinned(row, (res.selected || []).length);
        closeDrawer(row);
        row.querySelector("[data-or-providers]").focus();
        say(res.selected && res.selected.length ? "Providers pinned" : "Using any provider");
        refresh();
      } catch (err) {
        say(err.message, true);
        buttons.forEach((b) => { b.disabled = false; });
      }
    }
    drawer.querySelector("[data-or-save]").addEventListener("click", () => save(checked()));
    drawer.querySelector("[data-or-any]").addEventListener("click", () => save([]));
  }

  list.addEventListener("click", (event) => {
    const btn = event.target.closest("[data-or-providers]");
    if (!btn) return;
    const row = btn.closest("[data-or-row]");
    if (row.classList.contains("is-open")) closeDrawer(row);
    else openDrawer(row);
  });

  list.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const row = event.target.closest(".is-open");
    if (!row) return;
    closeDrawer(row);
    row.querySelector("[data-or-providers]").focus();
  });

  root.querySelectorAll("[data-or-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      view = btn.dataset.orView;
      root.querySelectorAll("[data-or-view]").forEach((b) => {
        const on = b === btn;
        b.classList.toggle("on", on);
        b.setAttribute("aria-pressed", on ? "true" : "false");
      });
      refresh();
    });
  });
  filter.addEventListener("input", refresh);
  filter.addEventListener("keydown", (event) => {
    if (event.key === "Enter") event.preventDefault();
  });
  refresh();
});

(function accountMenu() {
  const closers = new Map();
  document.querySelectorAll("[data-account]").forEach((root) => {
    const toggle = root.querySelector("[data-account-toggle]");
    const menu = root.querySelector("[data-account-menu]");
    if (!toggle || !menu) return;

    const closer = root.querySelector("[data-account-close]");
    const backId = "account:" + (toggle.id || Math.random().toString(36).slice(2));
    function setOpen(open) {
      const next = Boolean(open);
      const was = !menu.hidden;
      const focusInside = menu.contains(document.activeElement);
      root.classList.toggle("is-open", next);
      menu.hidden = !next;
      toggle.setAttribute("aria-expanded", next ? "true" : "false");
      if (next && !was) FuseBack.open(backId, () => setOpen(false));
      else if (!next && was) FuseBack.drop(backId);
      // The menu sits above its button in the DOM: move focus in on open, and
      // back to the button when it closes around the focus.
      if (next && !was) {
        const nav = menu.querySelector(".user-dock-nav");
        if (nav) nav.scrollTop = 0;
        menu.querySelector("nav a, form button")?.focus({ preventScroll: true });
      }
      else if (!next && was && focusInside) toggle.focus();
    }
    closers.set(root, () => setOpen(false));

    toggle.addEventListener("click", (event) => {
      event.stopPropagation();
      const next = menu.hidden;
      closers.forEach((close, other) => {
        if (other !== root) close();
      });
      setOpen(next);
    });
    closer?.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      setOpen(false);
    });
    document.addEventListener("click", (event) => {
      if (!root.contains(event.target)) setOpen(false);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape") setOpen(false);
    });
  });
})();

(function settingsRail() {
  const shell = document.querySelector("[data-settings]");
  const rail = document.querySelector("[data-app-rail]");
  const toggles = Array.from(document.querySelectorAll("[data-rail-toggle]"));
  const scrim = document.querySelector("[data-nav-scrim]");
  if (!shell || !rail || !toggles.length) return;

  // The mobile stage and its sheets share the visible area, including on
  // history restores and toolbar changes that do not resize the layout.
  const viewport = window.visualViewport;
  if (viewport) {
    const fitSheets = () => {
      const style = document.documentElement.style;
      if (Math.abs(viewport.scale - 1) > 0.01 || viewport.height <= 0) {
        style.removeProperty("--sheet-top");
        style.removeProperty("--sheet-height");
        return;
      }
      style.setProperty("--sheet-top", Math.max(0, viewport.offsetTop) + "px");
      style.setProperty("--sheet-height", viewport.height + "px");
    };
    viewport.addEventListener("resize", fitSheets);
    viewport.addEventListener("scroll", fitSheets);
    window.addEventListener("pageshow", fitSheets);
    window.addEventListener("resize", fitSheets);
    fitSheets();
  }

  // Back to chat returns to the chat this tab last left (chat/boot.js saves
  // it as the page hides); a tab that never showed one starts a new chat.
  try {
    const left = new URL(JSON.parse(sessionStorage.getItem("fuse.chat.resume.v1") || "null")?.url || "/chat", location.origin);
    const thread = left.pathname === "/chat" && left.searchParams.get("t");
    if (thread) document.querySelectorAll('a[href="/chat"]').forEach((a) => { a.href = "/chat?t=" + encodeURIComponent(thread); });
  } catch (_) {}

  const mobile = window.matchMedia("(max-width: 800px), (pointer: coarse) and (max-width: 1024px) and (max-height: 540px)");
  const STORE_WIDTH = "fuse.settings.railWidth";
  const WIDTH = { min: 14 * 16, max: 30 * 16, default: 19 * 16 };
  const background = shell.querySelectorAll(".settings-bar > :not([data-rail-toggle]), .settings-scroll");

  function clampWidth(px) {
    const deskMax = Math.min(WIDTH.max, Math.max(WIDTH.min, window.innerWidth - 340));
    return Math.round(Math.min(deskMax, Math.max(WIDTH.min, px)));
  }
  function applyWidth(px, persist) {
    shell.style.setProperty("--chat-history", px + "px");
    shell.querySelector("[data-rail-resize]")?.setAttribute("aria-valuenow", String(px));
    if (persist) {
      try { localStorage.setItem(STORE_WIDTH, String(px)); } catch (_) {}
    }
  }
  function currentWidth() {
    const raw = Number.parseFloat(shell.style.getPropertyValue("--chat-history"));
    return Number.isFinite(raw) ? raw : WIDTH.default;
  }

  function sync() {
    const drawer = mobile.matches && shell.classList.contains("is-history");
    const expanded = mobile.matches ? drawer : !shell.classList.contains("history-collapsed");
    toggles.forEach((btn) => {
      btn.setAttribute("aria-expanded", expanded ? "true" : "false");
      const label = btn.querySelector(".visually-hidden");
      if (label) label.textContent = expanded ? "Close sidebar" : "Open sidebar";
    });
    if (scrim) scrim.hidden = !drawer;
    document.body.classList.toggle("is-nav", drawer);
    background.forEach((el) => { el.inert = drawer; });
    rail.inert = !expanded;
  }

  function setDrawer(open) {
    const next = Boolean(open);
    const was = shell.classList.contains("is-history");
    shell.classList.toggle("is-history", next);
    document.body.classList.toggle("is-nav", next && mobile.matches);
    if (next && !was && mobile.matches) {
      FuseBack.open("settings-rail", () => setDrawer(false));
      rail.querySelector(".app-rail-nav a.on")?.scrollIntoView({ block: "center" });
    }
    else if (!next && was) FuseBack.drop("settings-rail");
    sync();
  }

  toggles.forEach((btn) => {
    btn.addEventListener("click", (event) => {
      event.stopPropagation();
      if (mobile.matches) setDrawer(!shell.classList.contains("is-history"));
      else {
        shell.classList.toggle("history-collapsed");
        sync();
      }
    });
  });
  const sheet = shell.querySelector("[data-nav-sheet]");
  const sheetScrim = shell.querySelector("[data-nav-sheet-scrim]");
  const sheetToggle = shell.querySelector("[data-nav-sheet-toggle]");
  const sheetFilter = shell.querySelector("[data-nav-sheet-filter]");
  const sheetEmpty = shell.querySelector("[data-nav-sheet-empty]");
  const sheetGroups = sheet ? Array.from(sheet.querySelectorAll("[data-nav-group]")) : [];
  const sheetTiles = sheet ? Array.from(sheet.querySelectorAll("[data-nav-tile]")) : [];
  const sheetBg = shell.querySelectorAll(".settings-bar, .settings-scroll, .app-dock");

  function filterSheet() {
    if (!sheetFilter) return;
    const words = sheetFilter.value.trim().toLowerCase().split(/\s+/).filter(Boolean);
    let any = false;
    sheetGroups.forEach((group) => {
      let groupHas = false;
      group.querySelectorAll("[data-nav-tile]").forEach((tile) => {
        const hay = tile.dataset.navHay || "";
        const hit = words.every((w) => hay.includes(w));
        tile.hidden = !hit;
        if (hit) groupHas = true;
      });
      group.hidden = !groupHas;
      if (groupHas) any = true;
    });
    if (sheetEmpty) sheetEmpty.hidden = any;
  }

  function setSheet(open) {
    if (!sheet) return;
    const next = Boolean(open) && mobile.matches;
    const was = !sheet.hidden;
    if (next === was) return;
    sheet.hidden = !next;
    if (sheetScrim) sheetScrim.hidden = !next;
    if (sheetToggle) sheetToggle.setAttribute("aria-expanded", next ? "true" : "false");
    sheetBg.forEach((el) => { el.inert = next; });
    if (next) {
      FuseBack.open("nav-sheet", () => setSheet(false));
      sheet.querySelector("[data-nav-sheet-close]").focus({ preventScroll: true });
      sheet.querySelector(".nav-sheet-tile.on")?.scrollIntoView({ block: "nearest" });
    } else {
      FuseBack.drop("nav-sheet");
      if (sheetFilter && sheetFilter.value) {
        sheetFilter.value = "";
        filterSheet();
      }
      if (was && mobile.matches) sheetToggle?.focus();
    }
  }

  sheetToggle?.addEventListener("click", (event) => {
    event.stopPropagation();
    setSheet(sheet?.hidden);
  });
  sheetScrim?.addEventListener("click", () => setSheet(false));
  shell.querySelector("[data-nav-sheet-close]")?.addEventListener("click", () => setSheet(false));
  sheetFilter?.addEventListener("input", filterSheet);
  sheetFilter?.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      if (sheetFilter.value) { sheetFilter.value = ""; filterSheet(); }
      else setSheet(false);
    } else if (event.key === "Enter") {
      const first = sheetTiles.find((t) => !t.hidden);
      if (first) { event.preventDefault(); first.click(); }
    }
  });
  if (scrim) scrim.addEventListener("click", () => setDrawer(false));
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    if (sheet && !sheet.hidden) {
      event.stopPropagation();
      setSheet(false);
      return;
    }
    if (mobile.matches && shell.classList.contains("is-history")) {
      event.stopPropagation();
      setDrawer(false);
    }
  });
  mobile.addEventListener("change", () => {
    setDrawer(false);
    setSheet(false);
    shell.classList.remove("history-collapsed");
    sync();
  });

  // Keep the hover-expanded narrow rail open across page switches until the pointer leaves it.
  const narrowRail = window.matchMedia("(min-width: 801px) and (max-width: 1279px)");
  rail.querySelector(".app-rail-nav")?.addEventListener("click", (event) => {
    if (!narrowRail.matches || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (!event.target.closest("a[href]")) return;
    if (document.documentElement.classList.contains("is-rail-open") || rail.offsetWidth > 80) {
      try { sessionStorage.setItem("fuse.rail.stayOpen", String(Date.now())); } catch (_) {}
    }
  });
  if (document.documentElement.classList.contains("is-rail-open")) {
    const drop = () => {
      document.documentElement.classList.remove("is-rail-open");
      document.removeEventListener("pointermove", outside);
      document.removeEventListener("pointerdown", outside);
      rail.removeEventListener("pointerleave", drop);
    };
    const outside = (event) => { if (!rail.contains(event.target)) drop(); };
    rail.addEventListener("pointerleave", drop);
    document.addEventListener("pointermove", outside, { passive: true });
    document.addEventListener("pointerdown", outside);
  }

  const resizeHandle = shell.querySelector("[data-rail-resize]");
  if (resizeHandle) {
    let savedWidth = 0;
    try { savedWidth = Number(localStorage.getItem(STORE_WIDTH)) || 0; } catch (_) {}
    if (savedWidth >= WIDTH.min && savedWidth <= WIDTH.max) applyWidth(savedWidth, false);
    let resizeRaf = 0;
    resizeHandle.addEventListener("pointerdown", (event) => {
      if (mobile.matches) return;
      event.preventDefault();
      try { resizeHandle.setPointerCapture(event.pointerId); } catch (_) {}
      resizeHandle.classList.add("is-dragging");
      document.body.classList.add("is-resizing-history");
      const onMove = (moveEvent) => {
        const rect = shell.getBoundingClientRect();
        cancelAnimationFrame(resizeRaf);
        resizeRaf = requestAnimationFrame(() => {
          applyWidth(clampWidth(moveEvent.clientX - rect.left), false);
        });
      };
      const onUp = () => {
        resizeHandle.classList.remove("is-dragging");
        document.body.classList.remove("is-resizing-history");
        resizeHandle.removeEventListener("pointermove", onMove);
        resizeHandle.removeEventListener("pointerup", onUp);
        resizeHandle.removeEventListener("pointercancel", onUp);
        applyWidth(clampWidth(currentWidth()), true);
      };
      resizeHandle.addEventListener("pointermove", onMove);
      resizeHandle.addEventListener("pointerup", onUp);
      resizeHandle.addEventListener("pointercancel", onUp);
    });
    resizeHandle.addEventListener("keydown", (event) => {
      const step = event.shiftKey ? 32 : 16;
      const now = currentWidth();
      const to = { ArrowRight: now + step, ArrowLeft: now - step, Home: WIDTH.min, End: WIDTH.max, Enter: WIDTH.default }[event.key];
      if (to === undefined) return;
      event.preventDefault();
      applyWidth(clampWidth(to), true);
    });
    resizeHandle.addEventListener("dblclick", () => applyWidth(WIDTH.default, true));
  }

  sync();
})();

document.querySelectorAll(".copy").forEach((el) => {
  let timer = 0;
  let savedTitle = null;
  el.addEventListener("click", async () => {
    clearTimeout(timer);
    el.querySelector(":scope > span.err")?.remove();
    // data-copy-from names the element whose text is copied, read at the click.
    const from = el.getAttribute("data-copy-from");
    const t = el.getAttribute("data-copy") || (from && document.querySelector(from)?.textContent) || el.textContent;
    if (savedTitle === null) savedTitle = el.getAttribute("title") || "";
    const label = el.querySelector(".catalog-copy");
    try {
      await navigator.clipboard.writeText(t.trim());
      el.classList.remove("err");
      if (savedTitle) el.setAttribute("title", savedTitle);
      else el.removeAttribute("title");
      el.removeAttribute("aria-label");
      if (label) label.textContent = "Copy";
      el.classList.add("ok");
      timer = setTimeout(() => {
        el.classList.remove("ok");
        savedTitle = null;
      }, 800);
    } catch (_) {
      el.classList.remove("ok");
      el.classList.add("err");
      el.setAttribute("title", "Clipboard copy failed. Select and copy the text manually.");
      el.setAttribute("aria-label", "Clipboard copy failed");
      if (label) label.textContent = "Copy failed";
      const failure = document.createElement("span");
      failure.className = "err";
      failure.textContent = " Copy failed";
      if (!label) el.appendChild(failure);
      timer = setTimeout(() => {
        el.classList.remove("err");
        if (savedTitle) el.setAttribute("title", savedTitle);
        else el.removeAttribute("title");
        savedTitle = null;
        el.removeAttribute("aria-label");
        if (label) label.textContent = "Copy";
        failure.remove();
      }, 2200);
    }
  });
});

const docsJump = document.querySelector("[data-docs-jump]");
if (docsJump) {
  const links = [...docsJump.querySelectorAll("a[href^='#']")];
  const mark = (id) => {
    links.forEach((link) => link.classList.toggle("on", link.getAttribute("href") === "#" + id));
  };
  links.forEach((link) => {
    link.addEventListener("click", () => mark((link.getAttribute("href") || "").slice(1)));
  });
  const sections = links
    .map((link) => document.getElementById((link.getAttribute("href") || "").slice(1)))
    .filter(Boolean);
  if (sections.length && "IntersectionObserver" in window) {
    const io = new IntersectionObserver(
      (entries) => {
        const vis = entries
          .filter((entry) => entry.isIntersecting)
          .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top)[0];
        if (!vis) return;
        mark(vis.target.id);
      },
      { rootMargin: "-20% 0px -65% 0px", threshold: [0, 0.15, 0.4] }
    );
    sections.forEach((section) => io.observe(section));
  }
}

// Section tabs: a .settings-jump nav of #anchors becomes real tabs, so a page
// with several long sections (Settings, admin Providers and Pools) shows one at
// a time instead of scrolling the whole shell to an anchor. The Sources rail
// ([data-section-tabs]) is the same thing drawn as a vertical list. A section
// belongs to a tab by its id or by data-section="<id>". The open tab survives
// a form post (sessionStorage per path) and is linkable (#id).
document.querySelectorAll("nav.settings-jump, nav[data-section-tabs]").forEach((nav) => {
  const links = Array.from(nav.querySelectorAll('a[href^="#"]'));
  if (!links.length) return;
  const ids = links.map((a) => a.getAttribute("href").slice(1));
  const scope = nav.parentElement;
  const members = (id) => Array.from(scope.querySelectorAll(`#${CSS.escape(id)}, [data-section="${id}"]`));
  if (!ids.every((id) => members(id).length)) return;
  const key = "fuse.tabs." + location.pathname;
  nav.setAttribute("role", "tablist");
  links.forEach((a) => {
    a.setAttribute("role", "tab");
    a.setAttribute("aria-controls", a.getAttribute("href").slice(1));
  });
  function show(id, push) {
    if (!ids.includes(id)) id = ids[0];
    links.forEach((a) => {
      const on = a.getAttribute("href") === "#" + id;
      a.classList.toggle("on", on);
      a.setAttribute("aria-selected", on ? "true" : "false");
      a.tabIndex = on ? 0 : -1;
    });
    // A hidden tab (Sources: a provider opened from Add source) leaves the
    // first visible one as the way in by keyboard.
    const active = links[ids.indexOf(id)];
    if (active.hidden) {
      const first = links.find((a) => !a.hidden);
      if (first) first.tabIndex = 0;
    } else if (nav.matches(".settings-jump") && nav.scrollWidth > nav.clientWidth) {
      nav.scrollLeft += active.getBoundingClientRect().left - nav.getBoundingClientRect().left - (nav.clientWidth - active.offsetWidth) / 2;
    }
    ids.forEach((other) => members(other).forEach((el) => { el.hidden = other !== id; }));
    try { sessionStorage.setItem(key, id); } catch (_) {}
    if (push) history.replaceState(history.state, "", "#" + id);
    const scroller = nav.closest(".settings-scroll");
    if (scroller && push) scroller.scrollTop = 0;
    document.dispatchEvent(new CustomEvent("fuse-section-tab", { detail: { id } }));
  }
  nav.addEventListener("click", (event) => {
    const a = event.target.closest('a[href^="#"]');
    if (!a) return;
    event.preventDefault();
    show(a.getAttribute("href").slice(1), true);
    a.focus();
  });
  const steps = { ArrowRight: 1, ArrowLeft: -1 };
  if (nav.getAttribute("aria-orientation") === "vertical") Object.assign(steps, { ArrowDown: 1, ArrowUp: -1 });
  nav.addEventListener("keydown", (event) => {
    const step = steps[event.key];
    if (!step) return;
    const live = links.filter((a) => !a.hidden);
    const i = live.indexOf(document.activeElement);
    if (i < 0) return;
    event.preventDefault();
    const next = live[(i + step + live.length) % live.length];
    show(next.getAttribute("href").slice(1), true);
    next.focus();
  });
  // #id first, then the tab the server picked (data-start: where a form's
  // message is), then the last one open.
  let start = location.hash.slice(1);
  if (!ids.includes(start)) start = nav.dataset.start || "";
  if (!ids.includes(start)) {
    try { start = sessionStorage.getItem(key) || ""; } catch (_) { start = ""; }
  }
  show(start, false);
  window.addEventListener("hashchange", () => { if (ids.includes(location.hash.slice(1))) show(location.hash.slice(1), false); });
});

document.querySelectorAll("[data-page-tabs]").forEach((nav) => {
  const root = nav.closest("[data-tab-root]") || document;
  nav.querySelectorAll("[data-tab]").forEach((button) => {
    const panel = root.querySelector(`[data-tab-panel="${CSS.escape(button.dataset.tab)}"]`);
    if (panel) {
      panel.id ||= "tabpanel-" + button.dataset.tab;
      button.setAttribute("aria-controls", panel.id);
    }
    button.addEventListener("click", () => {
      const tab = button.dataset.tab;
      nav.querySelectorAll("[data-tab]").forEach((item) => {
        const on = item === button;
        item.classList.toggle("on", on);
        item.setAttribute("aria-selected", on ? "true" : "false");
      });
      root.querySelectorAll("[data-tab-panel]").forEach((panel) => {
        panel.classList.toggle("hidden", panel.getAttribute("data-tab-panel") !== tab);
      });
    });
  });
});

// Sources on a phone: the rail is the first screen and a provider opens in its
// place as a back layer (FuseBack), so All sources and the phone's back both
// return to the list. Wider, both show side by side and data-view does
// nothing; the All sources button only shows narrow.
document.querySelectorAll(".sources-dir").forEach((dir) => {
  const nav = dir.querySelector("[data-section-tabs]");
  const back = dir.querySelector("[data-sources-back]");
  const narrow = () => getComputedStyle(back).display !== "none";
  const toTop = () => { const scroller = dir.closest(".settings-scroll"); if (scroller) scroller.scrollTop = 0; else window.scrollTo(0, 0); };
  const toList = () => {
    dir.dataset.view = "list";
    window.FuseBack.whenSettled(() => history.replaceState(history.state, "", location.pathname + location.search));
    toTop();
  };
  const opened = [location.hash.slice(1), nav.dataset.start].some((id) => id && dir.querySelector(`.sources-pane > #${CSS.escape(id)}`));
  dir.dataset.view = opened ? "pane" : "list";
  nav.addEventListener("click", (event) => {
    if (!event.target.closest('a[href^="#"]')) return;
    if (narrow() && dir.dataset.view === "list") {
      window.FuseBack.open("sources-pane", toList);
      toTop();
    }
    dir.dataset.view = "pane";
  }, true);
  back.addEventListener("click", () => {
    window.FuseBack.drop("sources-pane");
    toList();
  });
});

// Add source: every provider by group, A to Z, narrowed as you type to the
// names that start with what you typed (a pane can answer to several: x.ai
// and xAI API); arrows and Enter pick without the mouse. Picking
// opens that provider's pane through its (possibly hidden) rail link.
document.querySelectorAll("[data-source-picker]").forEach((dialog) => {
  const find = dialog.querySelector("[data-source-find]");
  const items = Array.from(dialog.querySelectorAll("[data-source-pick]"));
  const none = dialog.querySelector("[data-source-none]");
  const shown = () => items.filter((a) => !a.parentElement.hidden);
  let active = 0;
  function mark(i) {
    const list = shown();
    active = Math.max(0, Math.min(i, list.length - 1));
    items.forEach((a) => a.setAttribute("aria-selected", String(a === list[active])));
    if (!list[active]) return find.removeAttribute("aria-activedescendant");
    find.setAttribute("aria-activedescendant", list[active].id);
    if (dialog.open) list[active].scrollIntoView({ block: "nearest" });
  }
  function filter() {
    const q = find.value.trim().toLowerCase();
    items.forEach((a) => { a.parentElement.hidden = !a.dataset.name.split("|").some((name) => name.startsWith(q)); });
    dialog.querySelectorAll("[data-source-group]").forEach((group) => {
      group.hidden = !group.querySelector("li:not([hidden]) > [data-source-pick]");
    });
    none.hidden = shown().length > 0;
    mark(0);
  }
  find.addEventListener("input", filter);
  find.addEventListener("keydown", (event) => {
    const step = { ArrowDown: 1, ArrowUp: -1 }[event.key];
    if (step) {
      event.preventDefault();
      mark(active + step);
    } else if (event.key === "Enter") {
      event.preventDefault();
      const pick = shown()[active];
      if (pick) pick.click();
    }
  });
  dialog.addEventListener("click", (event) => {
    const pick = event.target.closest("[data-source-pick]");
    if (!pick) return;
    event.preventDefault();
    dialog.close();
    const tab = document.querySelector(`[data-section-tabs] a[href="${pick.getAttribute("href")}"]`);
    if (tab) tab.click();
  });
  dialog.addEventListener("close", () => { find.value = ""; filter(); });
  filter();
});

// Every other tablist (settings sections have their own above): one tab stop
// on the selected tab, arrow/Home/End keys select a neighbour by clicking it so
// each page's own handler runs, and the tab's panel (aria-controls) is a
// tabpanel labelled by the tab that is showing it.
document.querySelectorAll('[role="tablist"]:not(.settings-jump):not([data-section-tabs])').forEach((list, n) => {
  const tabs = Array.from(list.querySelectorAll('[role="tab"]'));
  if (!tabs.length) return;
  tabs.forEach((tab, i) => { tab.id ||= `tab-${n}-${i}`; });
  const sync = () => {
    const current = tabs.find((tab) => tab.getAttribute("aria-selected") === "true") || tabs[0];
    tabs.forEach((tab) => {
      tab.tabIndex = tab === current ? 0 : -1;
      const panel = document.getElementById(tab.getAttribute("aria-controls") || "");
      if (panel && tab === current) {
        panel.setAttribute("role", "tabpanel");
        panel.setAttribute("aria-labelledby", tab.id);
      }
    });
  };
  sync();
  new MutationObserver(sync).observe(list, { subtree: true, attributeFilter: ["aria-selected"] });
  list.addEventListener("keydown", (event) => {
    const live = tabs.filter((tab) => !tab.disabled && tab.getClientRects().length);
    const i = live.indexOf(document.activeElement);
    if (i < 0) return;
    const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: live.length - 1 }[event.key];
    if (to === undefined) return;
    event.preventDefault();
    const next = live[(to + live.length) % live.length];
    next.focus();
    next.click();
  });
});

const artGallery = document.querySelector("[data-art-gallery]");
if (artGallery) {
  const rel = (iso) => {
    const t = Date.parse(iso || "");
    if (!Number.isFinite(t)) return "";
    const s = Math.max(0, (Date.now() - t) / 1000);
    const [n, unit] = s < 60 ? [0, ""] : s < 3600 ? [s / 60, "min"] : s < 86400 ? [s / 3600, "h"] : s < 86400 * 30 ? [s / 86400, "d"] : [0, "date"];
    if (unit === "date") return new Date(t).toLocaleDateString();
    return unit ? `${Math.floor(n)}${unit === "min" ? " min" : unit} ago` : "just now";
  };
  artGallery.querySelectorAll("[data-art-when]").forEach((el) => {
    const label = rel(el.getAttribute("datetime"));
    if (label) {
      el.title = new Date(Date.parse(el.getAttribute("datetime"))).toLocaleString();
      el.textContent = label;
    }
  });
  const find = artGallery.querySelector("[data-art-find]");
  const none = artGallery.querySelector("[data-art-none]");
  const tabs = [...artGallery.querySelectorAll("[data-art-filter]")];
  let filter = "all";
  const apply = () => {
    const q = (find?.value || "").trim().toLowerCase();
    let shown = 0;
    artGallery.querySelectorAll("[data-art-row]").forEach((row) => {
      const ok = (filter === "all" || row.dataset.vis === filter) && (!q || row.dataset.find.includes(q));
      row.hidden = !ok;
      if (ok) shown += 1;
    });
    if (none) none.hidden = shown > 0;
  };
  find?.addEventListener("input", apply);
  tabs.forEach((tab) => tab.addEventListener("click", () => {
    filter = tab.dataset.artFilter;
    tabs.forEach((t) => {
      t.setAttribute("aria-pressed", t === tab ? "true" : "false");
      t.classList.toggle("is-on", t === tab);
    });
    apply();
  }));
}

const artifactPage = document.querySelector("[data-artifact-page]");
if (artifactPage) {
  const menus = artifactPage.querySelectorAll("details.artifact-menu");
  menus.forEach((menu) => menu.addEventListener("toggle", () => {
    if (menu.open) menus.forEach((other) => { if (other !== menu) other.open = false; });
  }));
  const frame = artifactPage.querySelector("[data-artifact-frame]");
  const live = artifactPage.querySelector("[data-artifact-live]");
  const errorBox = artifactPage.querySelector("[data-artifact-error]");
  const versionSelect = artifactPage.querySelector("[data-artifact-version]");
  versionSelect?.addEventListener("change", () => {
    const url = new URL(window.location.href);
    if (versionSelect.value === artifactPage.dataset.current) url.searchParams.delete("v");
    else url.searchParams.set("v", versionSelect.value);
    window.location.assign(url.toString());
  });
  // A pinned view keeps its content, but can acquire a newer version to
  // return to, and the owner can change the shared version in another tab.
  function updateBanner(meta, shown) {
    const icon = artifactPage.querySelector(".artifact-icon");
    icon.hidden = !meta.icon;
    icon.textContent = meta.icon;
    artifactPage.querySelector("[data-artifact-title]").textContent = meta.title;
    document.title = (meta.icon ? meta.icon + " " : "") + meta.title + " · Fuse";
    frame.title = meta.title;
    if (!meta.owner) return;
    const back = artifactPage.querySelector(".artifact-back");
    back.textContent = meta.thread_id ? "Chat" : "Artifacts";
    back.href = meta.thread_id ? "/chat?" + new URLSearchParams({ t: meta.thread_id, a: meta.identifier }) : "/artifacts";
    const title = artifactPage.querySelector('input[name="title"]');
    if (title.value === title.defaultValue) title.value = meta.title;
    title.defaultValue = meta.title;
    artifactPage.querySelector('form[action$="/delete"]').dataset.confirm = `Delete “${meta.title}”? This cannot be undone.`;
    const shared = meta.visibility === "public";
    const badge = artifactPage.querySelector(".badge");
    badge.textContent = shared ? "Shared" : "Private";
    badge.classList.toggle("on", shared);
    const menu = artifactPage.querySelector("[data-artifact-shared]");
    menu.style.display = shared ? "" : "none";
    artifactPage.querySelector("[data-artifact-private]").style.display = shared ? "none" : "";
    menu.querySelector("[data-copy]").dataset.copy = meta.share_url;
    menu.querySelector("p").textContent = `Anyone with the link can view ${meta.shared_version ? `v${meta.shared_version} only` : "the latest version"}.`;
    const history = meta.history.slice().reverse();
    versionSelect.closest("label").style.display = history.length < 2 ? "none" : "";
    versionSelect.replaceChildren(...history.map(({ version, note }) => {
      const latest = version === meta.version ? " (latest)" : "";
      const publicLabel = shared && version === (meta.shared_version || meta.version) ? " (shared)" : "";
      return new Option(`v${version}${latest}${publicLabel}${note ? " · " + note.slice(0, 48) : ""}`, version);
    }));
    versionSelect.value = shown;
    const pin = menu.querySelector("select");
    pin.form.style.display = history.length < 2 ? "none" : "";
    const chosen = pin.selectedOptions[0]?.defaultSelected ? null : pin.value;
    pin.replaceChildren(new Option("Always the latest", "latest", !meta.shared_version),
      ...history.map(({ version }) => new Option(`Only v${version}`, version, version === meta.shared_version)));
    pin.value = chosen || meta.shared_version || "latest";
    const restore = artifactPage.querySelector("[data-artifact-restore]");
    if (restore) restore.hidden = Number(shown) >= meta.version;
  }

  let tag = "";
  let polling = false;
  const poll = async () => {
    if (document.hidden || polling) return;
    polling = true;
    try {
      const res = await fetch(artifactPage.dataset.meta, { credentials: "same-origin", headers: tag ? { "If-None-Match": tag } : {} });
      if (res.status === 304 || !res.ok) return;
      const meta = await res.json();
      if (meta.owner !== Boolean(versionSelect)) return location.reload();
      const shown = artifactPage.dataset.pinned || String(meta.version);
      updateBanner(meta, shown);
      if (shown !== artifactPage.dataset.version) {
        frame.src = frame.getAttribute("src");
        errorBox.hidden = true;
        live.hidden = false;
        live.textContent = `Updated to v${shown}`;
      }
      artifactPage.dataset.version = shown;
      artifactPage.dataset.current = meta.version;
      tag = res.headers.get("ETag") || "";
    } catch (_) {
      // Leave the tag alone so a partial response is retried.
    } finally { polling = false; }
  };
  setInterval(poll, 8000);
  // The page bridge (app/artifacts.py _BRIDGE): links, copies and errors.
  window.addEventListener("message", (event) => {
    if (!frame || event.source !== frame.contentWindow) return;
    const data = event.data;
    if (!data || data.fuseArtifact !== 1) return;
    // Only after a click in the page: a shared page must not rewrite a
    // visitor's clipboard or raise a confirm by itself.
    const clicked = window.fuseFrameGesture(frame);
    if (data.type === "open" && clicked) {
      let url;
      try { url = new URL(String(data.url || "")); } catch (_) { return; }
      if (!/^https?:$/.test(url.protocol) || url.origin === location.origin) return;
      fuseConfirm(`Open this link from the page in a new tab?\n\n${url.href}`, { confirmLabel: "Open", focusYes: false })
        .then((ok) => ok && window.open(url.href, "_blank", "noopener,noreferrer"));
    } else if (data.type === "copy" || data.type === "compose") {
      if (!clicked) return;
      Promise.resolve().then(() => navigator.clipboard.writeText(String(data.text || "").slice(0, 200000)))
        .then(() => window.fuseUI?.toast({ key: "artifact-copy", msg: "Copied." }), () => window.fuseUI?.toast({ key: "artifact-copy", msg: "Could not copy: the browser refused the clipboard." }));
    } else if (data.type === "error" && errorBox) {
      errorBox.hidden = false;
      errorBox.textContent = `This page reported an error: ${String(data.message || "").slice(0, 300)}`;
    }
  });
}

document.addEventListener("submit", (event) => {
  const form = event.target;
  if (!(form instanceof HTMLFormElement)) return;
  const submitter = event.submitter || null;
  const hasSubmitterConfirm = Boolean(submitter && submitter.hasAttribute("data-confirm"));
  const hasFormConfirm = form.hasAttribute("data-confirm");
  if (!hasSubmitterConfirm && !hasFormConfirm) return;
  if (form.dataset.confirmed === "1") {
    delete form.dataset.confirmed;
    return;
  }
  event.preventDefault();
  const btn = submitter || form.querySelector('button[type="submit"], button:not([type]), input[type="submit"]');
  const confirmLabel = ((btn && (btn.textContent || btn.value)) || "Confirm").replace(/\s+/g, " ").trim() || "Confirm";
  const danger = submitter
    ? submitter.classList.contains("danger")
    : Boolean(form.querySelector("button.danger, .btn.danger"));
  const msg = (hasSubmitterConfirm ? submitter.getAttribute("data-confirm") : form.getAttribute("data-confirm")) || "Are you sure?";
  fuseConfirm(msg, {
    confirmLabel,
    danger,
  }).then((ok) => {
    if (!ok) return;
    form.dataset.confirmed = "1";
    if (typeof form.requestSubmit === "function") {
      if (submitter && submitter.isConnected) form.requestSubmit(submitter);
      else form.requestSubmit();
    } else form.submit();
  });
});

document.querySelectorAll("[data-dialog-open]").forEach((button) => {
  button.addEventListener("click", () => {
    const dialog = document.getElementById(button.getAttribute("data-dialog-open"));
    if (dialog && !dialog.open) dialog.showModal();
  });
});

document.querySelectorAll("dialog.modal").forEach((dialog) => {
  if (dialog.hasAttribute("data-confirm") && !dialog.id) return;
  dialog.querySelectorAll("[data-dialog-close]").forEach((button) => {
    button.addEventListener("click", () => dialog.close());
  });
  dialog.addEventListener("click", (event) => {
    if (event.target === dialog) dialog.close();
  });
  if (dialog.hasAttribute("data-auto-open")) dialog.showModal();
  const auth = dialog.querySelector("[data-auth-open]");
  if (auth && dialog.hasAttribute("data-auto-open")) {
    const href = auth.getAttribute("href");
    if (href) window.open(href, "_blank", "noopener");
  }
});

function syncSourceForm() {
  const type = document.querySelector("#source-type");
  if (!type) return;
  const v = type.value;
  document.querySelectorAll(".f-url").forEach((n) => n.classList.remove("hidden"));
  document.querySelectorAll(".f-llama").forEach((n) => n.classList.toggle("hidden", v !== "llama"));
  document.querySelectorAll(".f-keys").forEach((n) => n.classList.toggle("hidden", v === "llama"));
  document.querySelectorAll(".f-rot").forEach((n) => n.classList.toggle("hidden", v !== "openai"));
  document.querySelectorAll(".f-model").forEach((n) => n.classList.toggle("hidden", v !== "ollama"));
}
const typeSel = document.querySelector("#source-type");
if (typeSel) {
  typeSel.addEventListener("change", syncSourceForm);
  syncSourceForm();
}

async function pollDevice(endpoint, interval, redirect) {
  const panel = document.querySelector(`[data-device-poll][data-endpoint="${endpoint}"]`);
  const status = panel ? panel.querySelector(".poll-status") : null;
  let wait = Math.max(3, Number(interval) || 5) * 1000;
  async function tick() {
    try {
      const r = await fetch(endpoint, {
        method: "POST",
        headers: { "X-CSRF-Token": csrfToken() },
      });
      if (r.status === 401) {
        window.location.assign("/login");
        return;
      }
      const data = await r.json();
      if (data.ok) {
        // Let the sign-in chime finish before the page goes.
        const chimed = window.fuseSound?.play("done", { event: true });
        window.setTimeout(() => { window.location.href = redirect; }, chimed ? 300 : 0);
        return;
      }
      if (data.pending) {
        if (data.retry_after) wait = Math.max(3, Number(data.retry_after) || 5) * 1000;
        if (status) status.textContent = data.error || "Waiting for confirmation…";
        setTimeout(tick, wait);
        return;
      }
      if (status) status.textContent = data.error || "Sign-in failed.";
    } catch (e) {
      if (status) status.textContent = "Could not reach the server.";
      wait = Math.min(wait * 2, 30000);
      setTimeout(tick, wait);
    }
  }
  setTimeout(tick, wait);
}

document.querySelectorAll("[data-device-poll]").forEach((device) => {
  pollDevice(
    device.getAttribute("data-endpoint"),
    device.getAttribute("data-interval"),
    device.getAttribute("data-redirect") || window.location.pathname
  );
});

// A sign-in that leaves the site: POST the link (it changes state, so never a
// GET) and open the url it answers. A form cannot: the CSP's form-action
// 'self' blocks its redirect off the site.
document.querySelectorAll("a[data-post-link]").forEach((link) => {
  link.addEventListener("click", async (event) => {
    event.preventDefault();
    if (link.dataset.busy === "1") return;
    link.dataset.busy = "1";
    let url = "";
    try {
      const r = await fetch(link.getAttribute("href"), {
        method: "POST",
        headers: { Accept: "application/json", "X-CSRF-Token": csrfToken() },
      });
      if ((r.headers.get("content-type") || "").includes("application/json")) url = (await r.json()).url || "";
      else if (r.redirected) url = r.url;
    } catch {}
    window.location.assign(url || window.location.pathname);
  });
});

function escapeText(s) {
  return String(s || "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function probeBox(id) {
  const el = document.getElementById("probe-" + id);
  if (!el) return null;
  el.classList.remove("hidden");
  if (el.tagName === "TR") return el.querySelector("td") || el;
  return el;
}

function renderProbe(el, data) {
  if (!el) return;
  if (data.error && !(data.checks && data.checks.length)) {
    el.innerHTML = `<p class="callout fault" role="alert">${escapeText(data.error)}</p>`;
    return;
  }
  const items = (data.checks || [])
    .map((c) => {
      const kind = c.skip ? "skip" : c.ok ? "ok" : "bad";
      const mark = c.skip ? "skip" : c.ok ? "ok" : "fail";
      return `<li><span class="mark ${kind}">${mark}</span><span><b>${escapeText(c.name)}</b> <span class="detail">${escapeText(c.detail || "")}</span></span></li>`;
    })
    .join("");
  const ms = data.ms ? ` · ${data.ms}ms` : "";
  const head = data.ok
    ? `<p class="callout ok">Passed${ms}</p>`
    : `<p class="callout fault">Failed${ms}</p>`;
  el.innerHTML = `${head}<ul class="checks">${items}</ul>`;
}

document.querySelectorAll(".probe").forEach((btn) => {
  btn.addEventListener("click", async () => {
    const id = btn.getAttribute("data-source");
    if (!id) return;
    const out = probeBox(id);
    btn.disabled = true;
    const label = btn.textContent;
    btn.textContent = "Testing…";
    if (out) out.innerHTML = `<p class="pulse">Sending a short prompt and checking the wire…</p>`;
    try {
      const r = await fetch("/admin/sources/" + encodeURIComponent(id) + "/test", {
        method: "POST",
        headers: { "X-CSRF-Token": csrfToken() },
      });
      const data = await r.json();
      renderProbe(out, data);
    } catch (_) {
      renderProbe(out, { ok: false, error: "Could not reach the server.", checks: [] });
    } finally {
      btn.disabled = false;
      btn.textContent = label;
    }
  });
});

/* —— Shared toasts + vault unlock prompt (fuseUI) —— */
(() => {
  // fuse.vault.pw used to live in localStorage; the password is now held in
  // this page load only, so a reload re-prompts instead of caching a secret.
  const DISMISS_KEY = "fuse.vault.dismissed";
  let cachedUid = null;
  let cachedPw = "";
  const store = {
    load(uid) {
      return cachedPw && Number(cachedUid) === Number(uid) ? cachedPw : "";
    },
    save(uid, password) {
      cachedUid = Number(uid);
      cachedPw = String(password);
    },
    clear() {
      cachedUid = null;
      cachedPw = "";
    },
  };
  let toastRoot = null;
  let vaultEl = null;
  let vaultHandlers = [];
  let vaultUid = null;
  let autoTried = false;

  function csrf() {
    const el = document.querySelector('meta[name="csrf-token"]');
    return (el && el.getAttribute("content")) || "";
  }

  // Open modal dialogs, newest last. Everything outside the newest one is
  // inert, so the toast stack moves into it while it is open.
  const modals = [];
  new MutationObserver((records) => {
    let changed = false;
    records.forEach(({ target }) => {
      if (target.tagName !== "DIALOG") return;
      changed = true;
      const i = modals.indexOf(target);
      if (i >= 0) modals.splice(i, 1);
      if (target.open && target.matches(":modal")) modals.push(target);
    });
    if (changed) rehome();
  }).observe(document.documentElement, { subtree: true, attributes: true, attributeFilter: ["open"] });

  // The bars grow after first paint (Console adds its title line), so the
  // offset follows their size. Each bar is observed once: observe() reports
  // at once, so observing again from this callback would run it every frame.
  const barWatch = typeof ResizeObserver === "function" ? new ResizeObserver(() => rehome()) : null;
  const watchedBars = new Set();

  function rehome() {
    if (!toastRoot) return;
    const host = modals.filter((d) => d.open && d.isConnected).pop() || document.body;
    if (toastRoot.parentElement !== host) host.appendChild(toastRoot);
    // The stack hangs under the page's header bar (and chat's agent strip),
    // clear of the composer.
    let top = 0;
    watchedBars.forEach((bar) => {
      if (bar.isConnected) return;
      barWatch.unobserve(bar);
      watchedBars.delete(bar);
    });
    document.querySelectorAll(".chat-bar, [data-chat-bar], .chat-work").forEach((bar) => {
      if (barWatch && !watchedBars.has(bar)) {
        watchedBars.add(bar);
        barWatch.observe(bar);
      }
      if (bar.hidden) return;
      const r = bar.getBoundingClientRect();
      if (r.height && r.top < 200) top = Math.max(top, r.bottom);
    });
    top = Math.min(top, window.innerHeight * 0.4);
    toastRoot.style.setProperty("--toast-top", Math.round(top) + "px");
  }

  function ensureRoot() {
    if (!toastRoot) {
      toastRoot = document.createElement("div");
      toastRoot.className = "fuse-toasts";
    }
    rehome();
    return toastRoot;
  }

  function dismissed() {
    try {
      return sessionStorage.getItem(DISMISS_KEY) === "1";
    } catch (_) {
      return false;
    }
  }

  function setDismissed() {
    try {
      sessionStorage.setItem(DISMISS_KEY, "1");
    } catch (_) {}
  }

  function clearDismissed() {
    try {
      sessionStorage.removeItem(DISMISS_KEY);
    } catch (_) {}
  }

  // The one notice system on every page: toasts and notifications share one
  // stack (top right under the header bar; across the top on a phone).
  //
  // A toast answers something the user just did. kind: "idle" (info), "ok",
  // "warn" (a limit or a guardrail) or "err". It leaves after a reading time
  // set by its kind and length, unless ttl is given: ttl 0 keeps it until it
  // is closed or replaced (an action in flight, an error that still holds, an
  // offer with no deadline), and so does one with actions and no ttl.
  //
  // A notification reports something that happened elsewhere (another chat
  // finished, a secret was swapped). It adds "source" (the chat it is about,
  // shown over the title) and "onOpen" (the whole card opens it), and may
  // carry "actions" [{label, run, keep}]: each runs and closes the card
  // unless keep is set. "rows" [{label, text}] draws a table in place of msg
  // on a wider card; a row with no label spans both columns. "onDismiss" runs when the user closes it (the X, a
  // swipe, Escape on the card), never when code closes it.
  //
  // The clock only runs while the page is visible and the card is not
  // hovered, focused or touched, so nothing leaves unseen. A toast with the
  // same key changes in place. On a phone the stack folds to the newest card
  // and a "N more" chip that unfolds it; a card swiped sideways is closed.
  const MAX_TOASTS = 4;
  const X_ICON = '<svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';
  const narrow = window.matchMedia("(max-width: 800px)");
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  let stackOpen = false;
  let moreChip = null;

  function readMs(kind, text) {
    const n = text.length;
    if (kind === "err") return Math.min(12000, Math.max(6000, 2500 + n * 60));
    if (kind === "warn") return Math.min(10000, Math.max(5000, 2000 + n * 50));
    return Math.min(8000, Math.max(2500, 1600 + n * 45));
  }

  function toasts() {
    return toastRoot ? [...toastRoot.querySelectorAll(":scope > .fuse-toast:not(.is-leaving)")] : [];
  }

  // Phone: one card and a chip naming how many wait behind it.
  function restack() {
    if (!toastRoot) return;
    const list = toasts();
    const fold = narrow.matches && list.length > 1;
    if (!fold) stackOpen = false;
    toastRoot.classList.toggle("is-folded", fold && !stackOpen);
    toastRoot.classList.toggle("is-unfolded", fold && stackOpen);
    if (!fold) {
      moreChip?.remove();
      return;
    }
    if (!moreChip) {
      moreChip = document.createElement("button");
      moreChip.type = "button";
      moreChip.className = "fuse-toasts-more";
      moreChip.addEventListener("click", () => {
        stackOpen = !stackOpen;
        restack();
      });
    }
    moreChip.textContent = stackOpen ? "Show less" : (list.length - 1) + " more";
    moreChip.setAttribute("aria-expanded", String(stackOpen));
    toastRoot.appendChild(moreChip);
  }
  narrow.addEventListener?.("change", restack);

  function toast(opts) {
    opts = typeof opts === "string" ? { msg: opts } : opts || {};
    const key = opts.key || "";
    const existing = key && toasts().find((el) => el.dataset.toastKey === key);
    if (existing) {
      existing._ctrl.update(opts);
      return existing._ctrl;
    }
    const el = document.createElement("div");
    el.className = "fuse-toast is-idle";
    if (key) el.dataset.toastKey = key;
    el.innerHTML = '<div class="fuse-toast-body"><small></small><b></b><span></span><div class="fuse-toast-rows"></div><div class="fuse-toast-act"></div></div>' +
      '<button type="button" class="fuse-toast-x" aria-label="Dismiss">' + X_ICON + '</button>';
    const body = el.querySelector(".fuse-toast-body");
    const source = body.querySelector("small");
    const title = body.querySelector("b");
    const msg = body.querySelector("span");
    const rows = body.querySelector(".fuse-toast-rows");
    const act = body.querySelector(".fuse-toast-act");
    let timer = 0;
    let due = 0;
    let left = 0;
    let held = 0; // hover, focus and touch each hold the clock
    let kind = "";
    let current = {};
    const running = () => left > 0 && !held && !document.hidden;
    const arm = () => {
      window.clearTimeout(timer);
      if (!running()) return;
      due = Date.now() + left;
      timer = window.setTimeout(() => ctrl.close(), left);
    };
    const pause = () => {
      if (left > 0 && due) {
        window.clearTimeout(timer);
        left = Math.max(1500, due - Date.now());
        due = 0;
      }
    };
    const hold = (on) => {
      if (on) { pause(); held++; } else { held = Math.max(0, held - 1); arm(); }
    };
    const onVisibility = () => (document.hidden ? pause() : arm());
    const dismiss = () => {
      ctrl.close();
      if (typeof current.onDismiss === "function") current.onDismiss();
    };
    const ctrl = {
      el,
      timed: () => left > 0,
      update(next) {
        next = next || {};
        current = next;
        const k = next.kind || "idle";
        if (k !== kind && k === "err") window.fuseSound?.play("errorSoft");
        kind = k;
        const table = (next.rows || []).length > 0;
        el.className = "fuse-toast is-" + k + (next.onOpen ? " is-link" : "") + (next.source ? " is-note" : "") + (table ? " is-wide" : "");
        source.textContent = next.source || "";
        title.textContent = next.title || "";
        msg.textContent = table ? "" : next.msg || "";
        rows.replaceChildren();
        if (table) {
          const tbl = document.createElement("table");
          for (const row of next.rows) {
            const tr = tbl.insertRow();
            if (row.label) {
              const th = document.createElement("th");
              th.scope = "row";
              th.textContent = row.label;
              tr.append(th);
            }
            const td = tr.insertCell();
            td.textContent = row.text || "";
            if (!row.label) td.colSpan = 2;
          }
          rows.append(tbl);
        }
        const actions = (next.actions || []).slice();
        if (next.actionLabel) actions.push({ label: next.actionLabel, run: next.onAction, keep: true });
        act.replaceChildren(...actions.map((action, i) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "btn sm" + (i === 0 ? "" : " ghost");
          btn.textContent = action.label;
          btn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            if (!action.keep) ctrl.close();
            if (typeof action.run === "function") action.run();
          });
          return btn;
        }));
        if (next.onOpen) {
          body.tabIndex = 0;
          body.setAttribute("role", "button");
          body.setAttribute("aria-label", [next.source && "Open " + next.source, next.title, next.msg].filter(Boolean).join(". "));
        } else {
          body.removeAttribute("tabindex");
          body.removeAttribute("role");
          body.removeAttribute("aria-label");
        }
        const text = [next.source, next.title, next.msg].filter(Boolean).join(". ");
        window.fuseAnnounce?.(text, k === "err" || k === "warn");
        due = 0;
        left = next.ttl != null ? Number(next.ttl) || 0 : actions.length ? 0 : readMs(k, text);
        arm();
      },
      close() {
        if (el.classList.contains("is-leaving")) return;
        window.clearTimeout(timer);
        document.removeEventListener("visibilitychange", onVisibility);
        el.classList.add("is-leaving");
        const gone = () => {
          el.remove();
          restack();
        };
        if (reducedMotion.matches || !el.isConnected) gone();
        else {
          el.addEventListener("animationend", gone, { once: true });
          window.setTimeout(gone, 400);
        }
        restack();
      },
    };
    el._ctrl = ctrl;
    el.querySelector(".fuse-toast-x").addEventListener("click", (ev) => {
      ev.stopPropagation();
      dismiss();
    });
    body.addEventListener("click", (ev) => {
      if (!current.onOpen || ev.target.closest("button") || el.dataset.swiped) return;
      ctrl.close();
      current.onOpen();
    });
    el.addEventListener("keydown", (ev) => {
      if (ev.key === "Escape") {
        ev.stopPropagation();
        dismiss();
      } else if ((ev.key === "Enter" || ev.key === " ") && ev.target === body && current.onOpen) {
        ev.preventDefault();
        body.click();
      }
    });
    el.addEventListener("pointerenter", (ev) => { if (ev.pointerType === "mouse") hold(true); });
    el.addEventListener("pointerleave", (ev) => { if (ev.pointerType === "mouse") hold(false); });
    el.addEventListener("focusin", () => hold(true));
    el.addEventListener("focusout", () => hold(false));
    document.addEventListener("visibilitychange", onVisibility);
    // Swipe sideways to close (touch and pen; a mouse has the X).
    let drag = null;
    el.addEventListener("pointerdown", (ev) => {
      if (ev.pointerType === "mouse" || ev.target.closest("button")) return;
      drag = { x: ev.clientX, y: ev.clientY, t: Date.now(), dx: 0, on: false };
      delete el.dataset.swiped;
      hold(true);
    });
    el.addEventListener("pointermove", (ev) => {
      if (!drag) return;
      const dx = ev.clientX - drag.x;
      if (!drag.on) {
        if (Math.abs(ev.clientY - drag.y) > 10) { drag = null; hold(false); return; }
        if (Math.abs(dx) < 8) return;
        drag.on = true;
        el.setPointerCapture?.(ev.pointerId);
        el.classList.add("is-dragging");
      }
      drag.dx = dx;
      el.style.setProperty("--toast-dx", dx + "px");
    });
    const endDrag = () => {
      if (!drag) return;
      const { dx, on, t } = drag;
      drag = null;
      hold(false);
      el.classList.remove("is-dragging");
      if (!on) return;
      el.dataset.swiped = "1";
      window.setTimeout(() => delete el.dataset.swiped, 0);
      const fast = Math.abs(dx) / Math.max(1, Date.now() - t) > 0.6;
      if (Math.abs(dx) > Math.min(96, el.offsetWidth * 0.35) || (fast && Math.abs(dx) > 24)) {
        el.style.setProperty("--toast-dx", (dx < 0 ? -1 : 1) * el.offsetWidth + "px");
        el.classList.add("is-swiped");
        dismiss();
      } else {
        el.style.removeProperty("--toast-dx");
      }
    };
    el.addEventListener("pointerup", endDrag);
    el.addEventListener("pointercancel", endDrag);
    ensureRoot().prepend(el);
    ctrl.update(opts);
    // Too many at once: the oldest timed one goes first, a held one last.
    for (let list = toasts(); list.length > MAX_TOASTS; list = toasts()) {
      const oldest = list.reverse();
      (oldest.find((t) => t._ctrl.timed()) || oldest[0])._ctrl.close();
    }
    restack();
    return ctrl;
  }

  function closeVault() {
    const el = vaultEl;
    vaultEl = null;
    vaultHandlers = [];
    if (!el) return;
    if (el.open) el.close();
    el.remove();
    rehome();
  }

  function emitUnlocked() {
    clearDismissed();
    const fns = vaultHandlers.slice();
    closeVault();
    fns.forEach((fn) => {
      try {
        fn();
      } catch (_) {}
    });
  }

  function vaultPrompt(opts) {
    opts = opts || {};
    if (typeof opts.onUnlocked === "function" && !vaultHandlers.includes(opts.onUnlocked)) {
      vaultHandlers.push(opts.onUnlocked);
    }
    if (opts.error) clearDismissed();
    if (vaultEl) {
      const err = vaultEl.querySelector(".fuse-vault-err");
      if (err) {
        err.hidden = !opts.error;
        err.textContent = opts.error || "";
      }
      return;
    }
    // A modal like every other prompt: it stacks over an open dialog (the
    // project chooser asks for it) instead of sitting inert behind it.
    const el = document.createElement("dialog");
    el.className = "modal modal-confirm fuse-vault";
    el.setAttribute("aria-label", "Unlock machines");
    el.innerHTML =
      '<div class="modal-shell"><p class="fuse-vault-why"></p><form>' +
      '<label class="fuse-vault-field"><span>Account password</span>' +
      '<input type="password" maxlength="256" autocomplete="current-password" placeholder="Account password"></label>' +
      '<button type="submit" class="btn sm">Unlock</button></form>' +
      '<p class="callout fault fuse-vault-err" hidden></p>' +
      '<button type="button" class="fuse-vault-dismiss">Not now</button></div>';
    el.querySelector(".fuse-vault-why").textContent = opts.message || "Unlock machines to use SSH. Your account password unwraps those secrets here.";
    const form = el.querySelector("form");
    const input = el.querySelector("input");
    const submit = el.querySelector('button[type="submit"]');
    const err = el.querySelector(".fuse-vault-err");
    const dismiss = el.querySelector(".fuse-vault-dismiss");
    if (opts.error) {
      err.hidden = false;
      err.textContent = opts.error;
    }
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const password = input.value;
      if (!password) return;
      submit.disabled = true;
      try {
        const res = await fetch("/account/vault/unlock", {
          method: "POST",
          credentials: "same-origin",
          headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
          body: JSON.stringify({ password }),
        });
        if (res.ok) {
          if (vaultUid != null) store.save(vaultUid, password);
          input.value = "";
          emitUnlocked();
          return;
        }
        if (res.status === 400 || res.status === 401) store.clear();
        let detail = "Password is wrong.";
        try {
          const body = await res.json();
          const msg = body && body.detail && typeof body.detail === "string" ? body.detail : "";
          if (msg) detail = msg;
        } catch (_) {}
        err.hidden = false;
        err.textContent = detail;
      } catch (_) {
        err.hidden = false;
        err.textContent = "Could not reach Fuse. Try again.";
      } finally {
        submit.disabled = false;
      }
    });
    // Not now, Esc, the backdrop and the phone back gesture all dismiss it.
    dismiss.addEventListener("click", () => el.close());
    el.addEventListener("click", (event) => {
      if (event.target === el) el.close();
    });
    el.addEventListener("close", () => {
      if (vaultEl !== el) return;
      setDismissed();
      closeVault();
    });
    vaultEl = el;
    document.body.appendChild(el);
    el.showModal();
    input.focus();
  }

  async function tryStoredPassword() {
    if (vaultUid == null) return false;
    const password = store.load(vaultUid);
    if (!password) return false;
    try {
      const res = await fetch("/account/vault/unlock", {
        method: "POST",
        credentials: "same-origin",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf() },
        body: JSON.stringify({ password }),
      });
      if (res.ok) {
        store.save(vaultUid, password);
        return true;
      }
      if (res.status === 400 || res.status === 401) store.clear();
      return false;
    } catch (_) {
      return false;
    }
  }

  async function vaultGate(opts) {
    opts = opts || {};
    vaultUid = opts.uid != null ? Number(opts.uid) : vaultUid;
    if (opts.vault === "unlocked" || opts.hasSsh === false) return;
    if (typeof opts.onUnlocked === "function" && !vaultHandlers.includes(opts.onUnlocked)) {
      vaultHandlers.push(opts.onUnlocked);
    }
    if (!autoTried) {
      autoTried = true;
      if (await tryStoredPassword()) {
        emitUnlocked();
        return;
      }
    }
    if (!opts.force && dismissed()) return;
    vaultPrompt(opts);
  }

  window.fuseUI = {
    toast,
    vaultPrompt,
    vaultGate,
    closeVault,
    vault: store,
  };
})();

// A promote restarts Fuse, but a page left open for days (the desktop app,
// an installed phone app) keeps running the old UI against the new server.
// Each page carries the build it was rendered from (static_assets.build_id).
// The chat socket names the server's on every (re)connect, and a restart
// drops the socket; a page without it asks /build every POLL_MS, and every
// page asks when it is brought back.
// A stale page reloads itself without asking, as soon as nobody is using it:
// hidden, just brought back and not touched yet, or no input for IDLE_MS.
// There is no prompt because the page comes back as it was left (chat:
// static/chat/boot.js; settings pages: keepScroll below).
// It never reloads over work that only this page holds, which no reload can
// bring back. A page declares that with [data-no-reload] (content shown
// once) or window.fuseUnsaved(); any other typed field counts until its form
// submits, unless it is inside [data-reload-safe] (the page saves it itself,
// like the composer's synced draft).
(function buildWatch() {
  const page = document.querySelector('meta[name="fuse-build"]')?.content;
  if (!page) return;
  const POLL_MS = 2 * 60 * 1000;
  const IDLE_MS = 2 * 60 * 1000;
  const FRESH_MS = 5000;
  const RELOADED = "fuse.build.reloaded";
  const AUTO = "fuse.build.auto";
  const SEEN = "fuse.build.seen";
  let stale = "";
  let pushed = false;
  let polling = false;
  let polled = 0;
  let heard = 0;
  let lastInput = Date.now();
  // ponytail: a typed field that no form submits stays "unsaved" for the life
  // of the page, which then never reloads itself. Mark it [data-reload-safe]
  // and report it through fuseUnsaved if that bites.
  const typed = new Set();
  const TEXT = /^(textarea|text|email|url|password|number|tel)$/;

  document.addEventListener("input", (event) => {
    const el = event.target;
    if (!(el instanceof Element) || el.closest("[data-reload-safe]")) return;
    if (el.isContentEditable || TEXT.test(el.type)) typed.add(el);
  }, true);
  document.addEventListener("submit", (event) => {
    for (const el of typed) if (event.target.contains(el)) typed.delete(el);
  }, true);
  // A focused frame is an artifact in use: its state lives inside the frame,
  // and none of its input reaches this page.
  const held = () =>
    Boolean(document.querySelector("dialog[open], [data-no-reload]")) ||
    document.activeElement?.tagName === "IFRAME" ||
    Boolean(window.fuseUnsaved?.()) ||
    [...typed].some((el) => el.isConnected);
  const idle = () => Date.now() - lastInput > IDLE_MS;

  function tryReload() {
    if (held()) return;
    // One automatic reload per build. If what comes back still differs (a
    // cache in between, two servers on different builds), never a reload loop.
    try {
      if (sessionStorage.getItem(RELOADED) === stale) return;
    } catch (_) {
      return;
    }
    // Only into a server that answered moments ago: a reload that cannot load
    // leaves an error page, a blank window in the desktop app.
    if (Date.now() - heard > FRESH_MS) {
      poll(true);
      return;
    }
    try {
      sessionStorage.setItem(RELOADED, stale);
      sessionStorage.setItem(AUTO, "1");
    } catch (_) {
      return;
    }
    location.reload();
  }

  // The server just named its build. since: when the page was brought back.
  function check(build, since) {
    if (!build) return;
    heard = Date.now();
    // Equal again: rolled back to this page's build before the page reloaded.
    stale = build === page ? "" : build;
    if (stale && (document.hidden || (since && lastInput <= since) || idle())) tryReload();
  }

  // One request at a time: coming back fires several of the events below at once.
  async function poll(resumed) {
    if (polling) return;
    polling = true;
    const asked = polled = Date.now();
    let build = "";
    try {
      const res = await fetch("/build", { cache: "no-store", credentials: "omit" });
      if (res.ok) build = (await res.text()).trim();
    } catch (_) {}
    polling = false;
    check(build, resumed ? asked : 0);
  }

  // scroll includes a streaming reply following its tail: a page someone is
  // watching work is not idle. input includes dictated text.
  for (const name of ["pointerdown", "pointermove", "keydown", "wheel", "scroll", "input"]) {
    window.addEventListener(name, () => { lastInput = Date.now(); }, { capture: true, passive: true });
  }
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) poll(true);
    else if (stale) tryReload();
  });
  window.addEventListener("pageshow", (event) => { if (event.persisted) poll(true); });
  window.addEventListener("online", () => poll(false));
  window.setInterval(() => {
    if (stale) {
      if (document.hidden || idle()) tryReload();
    } else if (!pushed && !document.hidden && Date.now() - polled >= POLL_MS) {
      poll(false);
    }
  }, 10 * 1000);
  // The page an automatic reload comes back as says so, once: on the first
  // input, because the reload only happens while nobody is looking. The
  // account menu keeps when this browser got the build it runs.
  let auto = false;
  let seen = null;
  try {
    auto = Boolean(sessionStorage.getItem(AUTO));
    sessionStorage.removeItem(AUTO);
    seen = JSON.parse(localStorage.getItem(SEEN));
  } catch (_) {}
  if (auto || !seen || seen.build !== page) {
    seen = { build: page, at: Date.now(), auto };
    try { localStorage.setItem(SEEN, JSON.stringify(seen)); } catch (_) {}
  }
  for (const name of ["pointermove", "pointerdown", "keydown"]) {
    window.addEventListener(name, () => {
      if (auto) window.fuseUI.toast({ key: "fuse-build", title: "Fuse updated", msg: "This page refreshed itself to the latest version." });
      auto = false;
    }, { capture: true, passive: true });
  }
  const note = document.querySelector("[data-build-note]");
  const paintNote = () => {
    const m = Math.floor((Date.now() - seen.at) / 60000);
    const ago = m < 1 ? "just now" : m < 60 ? m + "m ago" : m < 1440 ? Math.floor(m / 60) + "h ago" : Math.floor(m / 1440) + "d ago";
    note.textContent = (seen.auto ? "Auto-updated " : "Updated ") + ago;
    note.title = "Build " + page + ", " + new Date(seen.at).toLocaleString();
    note.hidden = false;
  };
  if (note) {
    paintNote();
    document.querySelector("[data-account-toggle]")?.addEventListener("click", paintNote);
  }

  // static/chat/sync/stream.js, on the socket's ready.
  window.fuseBuild = (build) => {
    pushed = pushed || Boolean(build);
    check(build, 0);
  };
})();

// A view restored after a reload is held for a moment: the layout keeps
// moving after the first paint (fonts, late content, the agents strip above
// a transcript), so a single write lands short of the reader's line. Ends
// once things have settled, the reader moves, or same() says they went
// somewhere else.
window.fuseHold = function fuseHold(restore, same = () => true) {
  const until = performance.now() + 2000;
  let moved = false;
  for (const name of ["wheel", "touchstart", "pointerdown", "keydown"]) {
    window.addEventListener(name, () => { moved = true; }, { once: true, capture: true, passive: true });
  }
  (function step() {
    if (moved || !same()) return;
    restore();
    if (performance.now() < until) requestAnimationFrame(step);
  })();
};

// A reload (the build watcher's or the user's) keeps a settings page's
// reading position: browsers restore only the window's own scroll, and these
// pages scroll inside .settings-scroll.
(function keepScroll() {
  const box = document.querySelector(".settings-scroll");
  if (!box) return;
  const key = "fuse.scroll:" + location.pathname + location.search;
  try {
    const top = performance.getEntriesByType("navigation")[0]?.type === "reload" ? Number(sessionStorage.getItem(key)) || 0 : 0;
    sessionStorage.removeItem(key);
    if (top) window.fuseHold(() => { box.scrollTop = top; });
  } catch (_) {}
  window.addEventListener("pagehide", () => {
    try { sessionStorage.setItem(key, String(box.scrollTop)); } catch (_) {}
  });
})();

(function sourceShareForm() {
  // A private donor uses only their own accounts (the server enforces it too),
  // so "Nobody" locks the routing choice to "Only your accounts".
  document.querySelectorAll("[data-share-form]").forEach((form) => {
    const pool = form.querySelector("[data-share-use-pool]");
    const mine = form.querySelector('input[name="use"][value="mine"]');
    if (!pool || !mine) return;
    let chosen = pool.checked ? pool : mine;
    const sync = () => {
      const isPrivate = Boolean(form.querySelector("[data-share-private]")?.checked);
      if (isPrivate) {
        if (!pool.disabled) chosen = pool.checked ? pool : mine;
        mine.checked = true;
      } else if (pool.disabled) {
        chosen.checked = true;
      }
      pool.disabled = isPrivate;
    };
    form.querySelectorAll('input[name="share"]').forEach((input) => input.addEventListener("change", sync));
    form.querySelectorAll('input[name="use"]').forEach((input) => {
      input.addEventListener("change", () => {
        if (input.checked) chosen = input;
      });
    });
    sync();
  });

  // "People you pick": each person is a row with a hidden input the form
  // posts; the server says which emails are nobody's.
  document.querySelectorAll("[data-share-people]").forEach((box) => {
    const name = box.dataset.sharePeople;
    const input = box.querySelector("[data-share-person]");
    const list = box.querySelector("[data-share-list]");
    const empty = box.querySelector("[data-share-empty]");
    if (!input || !list) return;
    const sync = () => { if (empty) empty.hidden = list.children.length > 0; };
    const add = () => {
      const email = input.value.trim().toLowerCase();
      if (!email) return;
      if (!input.checkValidity()) { input.reportValidity(); return; }
      const taken = [...list.querySelectorAll("input")].some((el) => el.value.toLowerCase() === email);
      if (!taken) {
        const row = document.createElement("li");
        const who = document.createElement("span");
        who.className = "source-email";
        who.textContent = email;
        const keep = document.createElement("input");
        Object.assign(keep, { type: "hidden", name, value: email });
        const drop = document.createElement("button");
        Object.assign(drop, { type: "button", className: "btn ghost sm", textContent: "Remove" });
        drop.dataset.shareRemove = "";
        drop.setAttribute("aria-label", "Remove " + email);
        row.append(who, keep, drop);
        list.append(row);
      }
      input.value = "";
      input.focus();
      sync();
    };
    box.querySelector("[data-share-add]")?.addEventListener("click", add);
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); add(); }
    });
    list.addEventListener("click", (e) => {
      const drop = e.target.closest("[data-share-remove]");
      if (!drop) return;
      drop.closest("li")?.remove();
      sync();
      input.focus();
    });
  });

  // The closed "Limits for others" line says what is set, as it changes.
  document.querySelectorAll("[data-share-form] .share-terms").forEach((box) => {
    const out = box.querySelector("[data-share-summary]");
    const field = (suffix) => [...box.querySelectorAll("input")].find((el) => el.name.endsWith(suffix));
    const sync = () => {
      const person = field("cap_person")?.value.trim();
      const total = field("cap_total")?.value.trim();
      const stop = field("stop_at")?.value.trim().replace(/%$/, "");
      const some = [...box.querySelectorAll("input[type=radio]")].some((el) => el.value === "some" && el.checked);
      const models = some ? box.querySelectorAll(".share-model-list input:checked").length : 0;
      const parts = [
        person && person + " a person a day",
        total && total + " a day in all",
        stop && stop !== "100" && "stops at " + stop + "%",
        some && models + " model" + (models === 1 ? "" : "s"),
      ].filter(Boolean);
      if (out) out.textContent = parts.length ? parts.join(" · ") : "None";
    };
    box.addEventListener("input", sync);
    box.addEventListener("change", sync);
  });

  // A first choice is always in the rotation; leaving it out clears it.
  document.querySelectorAll("[data-share-form] .share-account").forEach((row) => {
    const use = row.querySelector('input[name="account"]');
    const first = row.querySelector('input[name="primary"]');
    const none = row.closest("form")?.querySelector('input[name="primary"][value=""]');
    if (!use || !first || !none) return;
    first.addEventListener("change", () => {
      if (first.checked) use.checked = true;
    });
    use.addEventListener("change", () => {
      if (!use.checked && first.checked) none.checked = true;
    });
  });
})();
