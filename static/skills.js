(() => {
  const root = document.querySelector("[data-skills]");
  if (!root) return;
  const cfgEl = document.getElementById("skills-config");
  let bundle = { skills: [], coding: false };
  try {
    bundle = JSON.parse(cfgEl ? cfgEl.textContent : "{}") || bundle;
  } catch (_) {}

  function csrf() {
    const el = document.querySelector('meta[name="csrf-token"]');
    return el ? el.getAttribute("content") : "";
  }

  async function api(path, opts) {
    const headers = { "X-CSRF-Token": csrf(), Accept: "application/json" };
    if (opts && opts.body && !(opts.body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
    }
    const res = await fetch(path, { ...opts, headers, credentials: "same-origin" });
    const text = await res.text();
    let data = {};
    try {
      data = text ? JSON.parse(text) : {};
    } catch (_) {
      data = { error: { message: text || res.statusText } };
    }
    if (!res.ok) {
      const errBody = data.error || {};
      const msg =
        (typeof errBody.message === "string" && errBody.message) ||
        (typeof data.detail === "string" && data.detail) ||
        res.statusText;
      const err = new Error(msg);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  const list = root.querySelector("[data-skill-list]");
  const empty = root.querySelector("[data-empty]");
  const pageError = root.querySelector("[data-page-error]");
  const searchForm = root.querySelector("[data-search-form]");
  const searchQ = root.querySelector("[data-search-q]");
  const searchError = root.querySelector("[data-search-error]");
  const searchResults = root.querySelector("[data-search-results]");
  const uploadForm = root.querySelector("[data-upload-form]");
  const uploadFile = root.querySelector("[data-upload-file]");
  const uploadError = root.querySelector("[data-upload-error]");
  const library = root.querySelector("[data-skill-library]");
  const ORIGIN = { bundled: "library", upload: "upload", github: "github", skills_sh: "skills.sh", chat: "chat" };
  const CATEGORIES = ["Plan", "Build", "Quality", "Design", "Docs", "Ops", "Research", "Agent"];
  // Library skills on at load, or added since, stay listed when switched off
  // until the next load, so a row never disappears under the pointer.
  const pinned = new Set();
  const pinEnabled = () => (bundle.skills || []).forEach((s) => { if (s.origin === "bundled" && s.enabled) pinned.add(s.slug); });
  pinEnabled();

  function mine() {
    return (bundle.skills || []).filter((s) => s.origin !== "bundled" || s.enabled || pinned.has(s.slug));
  }

  function showErr(el, msg) {
    if (!el) return;
    if (!msg) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.hidden = false;
    el.textContent = msg;
  }

  function originLabel(origin) {
    return ORIGIN[origin] || origin || "library";
  }

  async function setEnabled(skill, enabled) {
    const updated = await api("/skills/" + encodeURIComponent(skill.slug), {
      method: "PATCH",
      body: JSON.stringify({ enabled }),
    });
    const current = (bundle.skills || []).find((s) => s.slug === skill.slug) || skill;
    Object.assign(current, updated);
    if (current.origin === "bundled" && current.enabled) pinned.add(current.slug);
  }

  // A third-party skill with scripts turns on only from a review of its
  // files: every file in full, then Turn on approves exactly that version.
  let reviewing = null;
  let reviewGen = 0;
  const busySlugs = new Set();

  async function openReview(skill) {
    const gen = ++reviewGen;
    showErr(pageError, "");
    try {
      const data = await api("/skills/" + encodeURIComponent(skill.slug) + "/review");
      if (gen !== reviewGen) return;
      reviewing = { slug: skill.slug, data };
    } catch (err) {
      if (gen === reviewGen) showErr(pageError, err.message);
      return;
    }
    renderList();
    list.querySelector("[data-skill-review] summary")?.focus();
  }

  function reviewPanel(skill) {
    const data = reviewing.data;
    const panel = document.createElement("div");
    panel.className = "skills-review";
    panel.setAttribute("data-skill-review", "");
    const note = document.createElement("p");
    note.className = "skills-review-note";
    note.textContent = (data.source ? "From github.com/" + data.source + ", not made by Fuse. " : "")
      + "It has scripts that can run on your machines. Read every file before you turn it on.";
    panel.append(note);
    (data.files || []).forEach((file) => {
      const item = document.createElement("details");
      item.className = "skills-review-file";
      const name = document.createElement("summary");
      name.className = "mono";
      name.textContent = file.path;
      const pre = document.createElement("pre");
      pre.className = "mono";
      pre.textContent = file.text;
      item.append(name, pre);
      panel.append(item);
    });
    const foot = document.createElement("div");
    foot.className = "skills-review-foot";
    const hash = document.createElement("span");
    hash.className = "skills-review-hash mono";
    hash.textContent = "sha256 " + String(data.hash || "").slice(0, 12);
    hash.title = data.hash || "";
    const cancel = document.createElement("button");
    cancel.type = "button";
    cancel.className = "btn sm ghost";
    cancel.textContent = "Cancel";
    cancel.addEventListener("click", () => {
      reviewGen += 1;
      reviewing = null;
      renderList();
    });
    const ok = document.createElement("button");
    ok.type = "button";
    ok.className = "btn sm";
    ok.textContent = "Turn on";
    ok.addEventListener("click", async () => {
      showErr(pageError, "");
      ok.disabled = true;
      try {
        const updated = await api("/skills/" + encodeURIComponent(skill.slug) + "/approve", {
          method: "POST",
          body: JSON.stringify({ hash: data.hash }),
        });
        const current = (bundle.skills || []).find((s) => s.slug === skill.slug) || skill;
        Object.assign(current, updated);
        reviewGen += 1;
        reviewing = null;
        renderList();
      } catch (err) {
        ok.disabled = false;
        showErr(pageError, err.message);
      }
    });
    foot.append(hash, cancel, ok);
    panel.append(foot);
    return panel;
  }

  // Optional page-only controls: an All / On / Off filter and a text filter.
  // The chat Skills sheet renders the same list without them.
  const filterTabs = Array.from(root.querySelectorAll("[data-skill-filter]"));
  const findInput = root.querySelector("[data-skill-find]");
  let filter = "all";

  function paintCounts(items) {
    const on = items.filter((s) => s.enabled).length;
    const counts = { all: items.length, on, off: items.length - on };
    root.querySelectorAll("[data-skill-count]").forEach((el) => {
      el.textContent = String(counts[el.getAttribute("data-skill-count")] || 0);
    });
    filterTabs.forEach((tab) => {
      const isOn = tab.getAttribute("data-skill-filter") === filter;
      tab.classList.toggle("is-on", isOn);
      tab.setAttribute("aria-selected", String(isOn));
    });
  }

  function renderList() {
    const items = mine();
    list.innerHTML = "";
    empty.hidden = items.length > 0;
    paintCounts(items);
    const q = findInput ? (findInput.value || "").trim().toLowerCase() : "";
    const shown = items
      .filter((s) => filter === "all" || Boolean(s.enabled) === (filter === "on"))
      .filter((s) => !q || [s.slug, s.description, originLabel(s.origin)].some((v) => String(v || "").toLowerCase().includes(q)));
    if (items.length && !shown.length) {
      const none = document.createElement("p");
      none.className = "skills-none";
      none.textContent = q ? "No skills match." : filter === "on" ? "No skills are on." : "Every skill is on.";
      list.append(none);
    }
    shown.forEach((skill) => {
      const row = document.createElement("div");
      row.className = "skills-row" + (skill.enabled ? " is-enabled" : "");
      const slug = document.createElement("code");
      slug.className = "skills-slug";
      slug.textContent = "/" + skill.slug;
      const desc = document.createElement("p");
      desc.className = "skills-desc";
      desc.textContent = skill.description || "";
      const toggle = document.createElement("label");
      toggle.className = "skills-toggle";
      toggle.title = !skill.enabled ? "Off: costs no tokens"
        : skill.origin === "bundled" ? "On: loads in coding chats. Off sends it back to the library" : "On: loads in coding chats";
      const box = document.createElement("input");
      box.type = "checkbox";
      box.setAttribute("role", "switch");
      box.checked = Boolean(skill.enabled);
      box.disabled = busySlugs.has(skill.slug);
      box.addEventListener("change", async () => {
        if (busySlugs.has(skill.slug)) return;
        showErr(pageError, "");
        if (box.checked && skill.review) {
          box.checked = false;
          openReview(skill);
          return;
        }
        busySlugs.add(skill.slug);
        box.disabled = true;
        try {
          await setEnabled(skill, box.checked);
        } catch (err) {
          box.checked = Boolean(skill.enabled);
          showErr(pageError, err.message);
        } finally {
          busySlugs.delete(skill.slug);
          renderList();
          renderLibrary();
        }
      });
      const track = document.createElement("span");
      track.className = "skills-switch";
      track.setAttribute("aria-hidden", "true");
      const lab = document.createElement("span");
      lab.className = "visually-hidden";
      lab.textContent = "Enable " + skill.slug;
      toggle.append(box, track, lab);
      const actions = document.createElement("div");
      actions.className = "skills-row-actions";
      if (skill.can_remove && skill.origin !== "bundled") {
        const del = document.createElement("button");
        del.type = "button";
        del.className = "btn sm ghost";
        del.textContent = "Remove";
        del.disabled = busySlugs.has(skill.slug);
        del.addEventListener("click", async () => {
          if (busySlugs.has(skill.slug)) return;
          showErr(pageError, "");
          busySlugs.add(skill.slug);
          del.disabled = true;
          try {
            await api("/skills/" + encodeURIComponent(skill.slug), { method: "DELETE" });
            bundle = await api("/skills/api");
            syncSearchButtons();
          } catch (err) {
            showErr(pageError, err.message);
          } finally {
            busySlugs.delete(skill.slug);
            renderList();
          }
        });
        actions.append(del);
      }
      const meta = document.createElement("div");
      meta.className = "skills-row-meta";
      meta.append(slug);
      if (skill.origin !== "bundled") {
        const origin = document.createElement("span");
        origin.className = "skills-origin";
        origin.textContent = originLabel(skill.origin);
        meta.append(origin);
      }
      if (skill.review) {
        const flag = document.createElement("span");
        flag.className = "skills-origin is-review";
        flag.textContent = "has scripts, review to turn on";
        meta.append(flag);
      }
      const copy = document.createElement("div");
      copy.className = "skills-row-copy";
      copy.append(meta, desc);
      row.append(toggle, copy, actions);
      if (reviewing && reviewing.slug === skill.slug) row.append(reviewPanel(skill));
      list.append(row);
    });
  }

  filterTabs.forEach((tab) => {
    tab.addEventListener("click", () => {
      filter = tab.getAttribute("data-skill-filter") || "all";
      renderList();
    });
  });
  findInput?.addEventListener("input", renderList);

  // —— Library: the bundled skills, added with one click; Import holds
  // skills.sh search and upload. A dialog on the Skills page; in a chat
  // Skills sheet it is the sheet's second screen (inline).
  const inline = Boolean(library) && library.tagName !== "DIALOG";
  const home = inline ? Array.from(root.querySelectorAll(".skills-installed, .skills-actions")) : [];
  const headTitle = root.querySelector("[data-skills-title]");
  const headSub = root.querySelector("[data-skills-sub]");
  const headText = [headTitle?.textContent, headSub?.textContent];
  const libFind = library?.querySelector("[data-lib-find]");
  const libCats = library?.querySelector("[data-lib-cats]");
  const libList = library?.querySelector("[data-lib-list]");
  let libCat = "";
  const libSub = inline ? headSub : library?.querySelector("[data-lib-sub]");
  const LIB_SUB = {
    library: "Built into Fuse and checked. Adding one turns it on.",
    import: "From outside Fuse and not checked. Read a skill before you turn it on.",
  };
  // The category row scrolls sideways on narrow screens; fade it while more is hidden.
  const fadeCats = () => libCats?.classList.toggle("is-scrolling", libCats.scrollWidth - libCats.scrollLeft - libCats.clientWidth > 2);

  function libTab(name) {
    library.querySelectorAll("[data-lib-tab]").forEach((tab) => {
      const on = tab.getAttribute("data-lib-tab") === name;
      tab.classList.toggle("is-on", on);
      tab.setAttribute("aria-selected", String(on));
    });
    library.querySelectorAll("[data-lib-pane]").forEach((pane) => {
      pane.hidden = pane.getAttribute("data-lib-pane") !== name;
    });
    if (libSub) libSub.textContent = LIB_SUB[name];
  }

  function renderLibrary() {
    if (!library) return;
    const items = (bundle.skills || []).filter((s) => s.origin === "bundled");
    const count = library.querySelector("[data-lib-count]");
    if (count) count.textContent = String(items.length);
    const cats = Array.from(new Set(items.map((s) => s.category || "Other")));
    cats.sort((a, b) => (CATEGORIES.indexOf(a) + 1 || 99) - (CATEGORIES.indexOf(b) + 1 || 99) || a.localeCompare(b));
    if (libCat && !cats.includes(libCat)) libCat = "";
    libCats.innerHTML = "";
    ["", ...cats].forEach((cat) => {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "skills-chip" + (cat === libCat ? " is-on" : "");
      chip.setAttribute("aria-pressed", String(cat === libCat));
      chip.textContent = cat || "All";
      chip.addEventListener("click", () => {
        libCat = cat;
        renderLibrary();
      });
      libCats.append(chip);
    });
    fadeCats();
    const q = (libFind.value || "").trim().toLowerCase();
    const shown = items
      .filter((s) => !libCat || (s.category || "Other") === libCat)
      .filter((s) => !q || [s.slug, s.description, s.category].some((v) => String(v || "").toLowerCase().includes(q)));
    libList.innerHTML = "";
    if (!shown.length) {
      const none = document.createElement("p");
      none.className = "skills-none";
      none.textContent = "No library skills match.";
      libList.append(none);
    }
    shown.forEach((skill) => {
      const row = document.createElement("div");
      row.className = "skills-lib-item" + (skill.enabled ? " is-enabled" : "");
      const slug = document.createElement("code");
      slug.className = "skills-slug";
      slug.textContent = "/" + skill.slug;
      const cat = document.createElement("span");
      cat.className = "skills-origin";
      cat.textContent = skill.category || "Other";
      const meta = document.createElement("div");
      meta.className = "skills-row-meta";
      meta.append(slug, cat);
      const desc = document.createElement("p");
      desc.className = "skills-desc";
      desc.textContent = skill.description || "";
      desc.title = skill.description || "";
      const copy = document.createElement("div");
      copy.className = "skills-row-copy";
      copy.append(meta, desc);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn sm" + (skill.enabled ? " ghost" : "");
      btn.textContent = skill.enabled ? "Added" : "Add";
      btn.setAttribute("aria-pressed", String(Boolean(skill.enabled)));
      btn.setAttribute("aria-label", (skill.enabled ? "Remove " : "Add ") + skill.slug);
      btn.disabled = busySlugs.has(skill.slug);
      btn.addEventListener("click", async () => {
        if (busySlugs.has(skill.slug)) return;
        showErr(pageError, "");
        busySlugs.add(skill.slug);
        btn.disabled = true;
        try {
          await setEnabled(skill, !skill.enabled);
        } catch (err) {
          showErr(pageError, err.message);
        } finally {
          busySlugs.delete(skill.slug);
          renderList();
          renderLibrary();
          libList.querySelector(`[aria-label$=" ${CSS.escape(skill.slug)}"]`)?.focus();
        }
      });
      row.append(copy, btn);
      libList.append(row);
    });
  }

  if (library) {
    library.querySelectorAll("[data-lib-tab]").forEach((tab) => {
      tab.addEventListener("click", () => libTab(tab.getAttribute("data-lib-tab")));
    });
    libFind.addEventListener("input", renderLibrary);
    libCats.addEventListener("scroll", fadeCats, { passive: true });
    window.addEventListener("resize", fadeCats);
    const showLibrary = (on) => {
      library.hidden = !on;
      home.forEach((el) => { el.hidden = on; });
      if (headTitle) headTitle.textContent = on ? "Add skills" : headText[0];
      if (headSub && !on) headSub.textContent = headText[1];
    };
    if (inline) {
      library.querySelector("[data-lib-back]")?.addEventListener("click", () => {
        showLibrary(false);
        root.querySelector('[data-library-open="library"]')?.focus();
      });
      // A closed sheet opens on your skills next time.
      new MutationObserver(() => { if (root.hidden) showLibrary(false); })
        .observe(root, { attributes: true, attributeFilter: ["hidden"] });
    }
    // The page's own buttons sit in its top bar, outside the list.
    (inline ? root : document).querySelectorAll("[data-library-open]").forEach((button) => {
      button.addEventListener("click", () => {
        libTab(button.getAttribute("data-library-open"));
        renderLibrary();
        if (inline) showLibrary(true);
        else if (!library.open) library.showModal();
        fadeCats();
        (button.getAttribute("data-library-open") === "import" ? searchQ : libFind)?.focus({ preventScroll: true });
      });
    });
  }

  function hitKey(hit) {
    return hit.id || (hit.source ? hit.source + "/" + (hit.skillId || "") : "");
  }

  function installedKeys() {
    return new Set((bundle.skills || []).map((s) => s.source_id || "").filter(Boolean));
  }

  function setBtnState(btn, state) {
    if (state === "busy") {
      btn.disabled = true;
      btn.classList.add("is-busy");
      btn.classList.remove("is-done");
      btn.setAttribute("aria-busy", "true");
      btn.innerHTML = '<span class="spin" aria-hidden="true"></span>';
      btn.title = "Installing…";
      return;
    }
    btn.removeAttribute("aria-busy");
    btn.title = "";
    if (state === "done") {
      btn.disabled = true;
      btn.classList.remove("is-busy");
      btn.classList.add("is-done");
      btn.style.minWidth = "";
      btn.textContent = "Installed";
      return;
    }
    btn.disabled = false;
    btn.classList.remove("is-busy", "is-done");
    btn.style.minWidth = "";
    btn.textContent = "Install";
  }

  function syncSearchButtons() {
    if (!searchResults) return;
    const installed = installedKeys();
    searchResults.querySelectorAll("button[data-hit-key]").forEach((btn) => {
      if (btn.classList.contains("is-busy")) return;
      setBtnState(btn, installed.has(btn.dataset.hitKey) ? "done" : "idle");
    });
  }

  function renderHits(hits) {
    searchResults.innerHTML = "";
    const installed = installedKeys();
    (hits || []).forEach((hit) => {
      const row = document.createElement("div");
      row.className = "skills-hit";
      const name = document.createElement("strong");
      name.textContent = hit.name || hit.skillId;
      const src = document.createElement("span");
      src.className = "mono";
      src.textContent = hit.source || "";
      const installs = document.createElement("span");
      installs.className = "skills-installs";
      installs.textContent = (hit.installs || 0).toLocaleString() + " installs";
      const link = document.createElement("a");
      link.href = hit.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.textContent = "skills.sh";
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn sm";
      const key = hitKey(hit);
      btn.dataset.hitKey = key;
      if (installed.has(key)) setBtnState(btn, "done");
      else btn.textContent = "Install";
      btn.addEventListener("click", async () => {
        if (btn.disabled) return;
        showErr(searchError, "");
        btn.style.minWidth = btn.offsetWidth + "px";
        setBtnState(btn, "busy");
        try {
          const row = await api("/skills/install", {
            method: "POST",
            body: JSON.stringify({
              id: hit.id,
              source: hit.source,
              skill_id: hit.skillId,
            }),
          });
          if (row && row.source_id) installed.add(row.source_id);
          setBtnState(btn, "done");
          bundle = await api("/skills/api");
          renderList();
        } catch (err) {
          setBtnState(btn, "idle");
          showErr(searchError, err.message);
        }
      });
      const info = document.createElement("div");
      info.className = "skills-hit-copy";
      const sub = document.createElement("span");
      sub.className = "skills-hit-meta";
      sub.append(src, installs, link);
      info.append(name, sub);
      row.append(info, btn);
      searchResults.append(row);
    });
  }

  let searchGen = 0;

  searchForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    showErr(searchError, "");
    const q = (searchQ.value || "").trim();
    if (q.length < 2) {
      showErr(searchError, "Type at least two characters.");
      return;
    }
    // One search at a time, and only the latest may paint.
    const gen = ++searchGen;
    const submit = searchForm.querySelector('[type="submit"]');
    if (submit) {
      submit.disabled = true;
      submit.setAttribute("aria-busy", "true");
    }
    try {
      const data = await api("/skills/catalog?q=" + encodeURIComponent(q));
      if (gen !== searchGen) return;
      renderHits(data.skills || []);
      if (!(data.skills || []).length) showErr(searchError, "No skills match.");
    } catch (err) {
      if (gen === searchGen) showErr(searchError, err.message);
    } finally {
      if (gen === searchGen && submit) {
        submit.disabled = false;
        submit.removeAttribute("aria-busy");
      }
    }
  });

  uploadForm?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = uploadForm.querySelector('[type="submit"]');
    if (submit?.disabled) return;
    showErr(uploadError, "");
    const file = uploadFile && uploadFile.files && uploadFile.files[0];
    if (!file) {
      showErr(uploadError, "Choose a .zip or SKILL.md.");
      return;
    }
    const body = new FormData();
    body.append("file", file);
    if (submit) submit.disabled = true;
    if (uploadFile) uploadFile.disabled = true;
    try {
      await api("/skills/upload", { method: "POST", body });
      uploadFile.value = "";
      bundle = await api("/skills/api");
      renderList();
      syncSearchButtons();
    } catch (err) {
      showErr(uploadError, err.message);
    } finally {
      if (submit) submit.disabled = false;
      if (uploadFile) uploadFile.disabled = false;
    }
  });

  // The chat page inlines no list (its sheet is hidden until opened): the
  // first open reads it, and a failed read tries again on the next open.
  if (bundle.lazy) {
    let reading = false;
    const read = async () => {
      if (root.hidden || reading || !bundle.lazy) return;
      reading = true;
      showErr(pageError, "");
      try {
        bundle = await api("/skills/api");
        pinEnabled();
        renderList();
        if (inline && !library.hidden) renderLibrary();
      } catch (err) {
        showErr(pageError, err.message);
      } finally {
        reading = false;
      }
    };
    new MutationObserver(read).observe(root, { attributes: true, attributeFilter: ["hidden"] });
    read();
  } else {
    renderList();
  }
})();
