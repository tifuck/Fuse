/* Settings search: filters the settings page as you type. A setting matches
   when every word typed starts a word in its name, help text, choices (a
   select's options too), section name or data-search keywords; one wrong
   letter is forgiven in words of five letters or more. A section whose name
   matches shows whole. */

export function words(text) {
  return String(text || "").toLowerCase().split(/[^\p{L}\p{N}]+/u).filter(Boolean);
}

// At most one inserted, dropped or changed letter between a and b.
function near(a, b) {
  if (Math.abs(a.length - b.length) > 1) return false;
  let i = 0, j = 0, edits = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) { i++; j++; continue; }
    if (++edits > 1) return false;
    if (a.length > b.length) i++;
    else if (a.length < b.length) j++;
    else { i++; j++; }
  }
  return edits + (a.length - i) + (b.length - j) <= 1;
}

export function wordMatches(token, word) {
  if (word.startsWith(token)) return true;
  return token.length >= 5 && (near(token, word) || near(token, word.slice(0, token.length)));
}

export function matches(tokens, hay) {
  return tokens.every((token) => hay.some((word) => wordMatches(token, word)));
}

const UNITS = ".set-row, .set-secret, .ap-switch, .ap-section:not(:has(.ap-switch))";

function bind(root) {
  const input = root.querySelector("[data-set-search]");
  if (!input) return;
  const empty = root.querySelector("[data-set-empty]");
  const jump = root.querySelector(".set-jump");
  const finder = root.querySelector(".set-find");
  new ResizeObserver(([entry]) => {
    root.style.setProperty("--set-find-height", entry.borderBoxSize[0].blockSize + "px");
  }).observe(finder, { box: "border-box" });
  const sections = Array.from(root.querySelectorAll(".set"));
  const keywords = (el) => [el.dataset.search || "", ...Array.from(el.querySelectorAll("[data-search]"), (e) => e.dataset.search)].join(" ");
  let index = null;
  const memList = root.querySelector("[data-memory-list]");
  let memObserver = null;
  if (memList && typeof MutationObserver !== "undefined") {
    memObserver = new MutationObserver(() => {
      index = null;
      if (input.value) apply();
    });
    memObserver.observe(memList, { childList: true, subtree: true, characterData: true });
  }
  // Text node by text node: a label and its help, or a select's options, sit
  // side by side in the markup with nothing between them.
  const text = (el) => {
    const parts = [];
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) parts.push(node.data);
    return parts.join(" ");
  };

  // Built on the first search: Appearance fills its fonts and time zones after load.
  function build() {
    return sections.map((section) => {
      const title = section.querySelector(".set-head h2")?.textContent || "";
      const own = words(title + " " + (section.dataset.search || ""));
      const units = Array.from(section.querySelectorAll(UNITS), (el) => ({ el, hay: words(`${text(el)} ${keywords(el)} ${title}`) }));
      const groups = Array.from(section.querySelectorAll(".ap-section:has(.ap-switch)"), (el) => ({
        el,
        hay: words(`${text(el.querySelector(".ap-intro") || el)} ${el.dataset.search || ""} ${title}`),
        units: units.filter((u) => el.contains(u.el)),
      }));
      return { section, own, units, groups, link: jump?.querySelector(`a[href="#${section.id}"]`) };
    });
  }

  function highlight(el, tokens, ranges) {
    const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT, {
      acceptNode: (node) => (node.parentElement.closest("select, textarea, script, style") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
    });
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const low = node.data.toLowerCase();
      for (const token of tokens) {
        for (let at = low.indexOf(token); at >= 0; at = low.indexOf(token, at + token.length)) {
          if (at > 0 && /[\p{L}\p{N}]/u.test(low[at - 1])) continue;
          const range = new Range();
          range.setStart(node, at);
          range.setEnd(node, at + token.length);
          ranges.push(range);
        }
      }
    }
  }

  // A select hides its options: name the ones that matched beside it.
  function noteOptions(el, tokens) {
    el.querySelectorAll("select").forEach((select) => {
      const hits = Array.from(select.options).filter((o) => tokens.some((t) => words(o.textContent).some((w) => wordMatches(t, w))));
      if (!hits.length || hits.length === select.options.length) return;
      const note = document.createElement("small");
      note.className = "set-hit-note";
      note.textContent = "Option: " + hits.slice(0, 3).map((o) => o.textContent.trim()).join(", ") + (hits.length > 3 ? ", …" : "");
      select.after(note);
    });
  }

  function apply() {
    const tokens = words(input.value);
    root.querySelectorAll(".set-hit-note").forEach((el) => el.remove());
    root.querySelectorAll(".is-hit").forEach((el) => el.classList.remove("is-hit"));
    const ranges = [];
    let any = false;
    index ||= build();
    for (const s of index) {
      const filtering = tokens.length > 0 && !matches(tokens, s.own);
      s.section.classList.toggle("is-filtering", filtering);
      let shown = !filtering;
      if (filtering) {
        for (const g of s.groups) {
          if (matches(tokens, g.hay)) g.units.forEach((u) => u.el.classList.add("is-hit"));
        }
        for (const u of s.units) {
          if (!u.el.classList.contains("is-hit") && !matches(tokens, u.hay)) continue;
          u.el.classList.add("is-hit");
          u.el.closest(".ap-section")?.classList.add("is-hit");
          highlight(u.el, tokens, ranges);
          noteOptions(u.el, tokens);
          shown = true;
        }
      } else if (tokens.length) {
        highlight(s.section.querySelector(".set-head h2"), tokens, ranges);
      }
      s.section.classList.toggle("is-unmatched", !shown);
      if (s.link) s.link.hidden = !shown;
      any ||= shown;
    }
    if (empty) empty.hidden = any;
    if (window.CSS?.highlights) CSS.highlights.set("set-hit", new Highlight(...ranges));
    memObserver?.takeRecords();
  }

  function first() {
    const s = (index || []).find((x) => !x.section.classList.contains("is-unmatched"));
    return s && (s.section.classList.contains("is-filtering") ? s.section.querySelector(".is-hit") || s.section : s.section);
  }

  input.addEventListener("input", apply);
  input.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && input.value) {
      event.preventDefault();
      event.stopPropagation();
      input.value = "";
      apply();
    } else if (event.key === "Enter") {
      event.preventDefault();
      const target = first();
      if (!target) return;
      target.scrollIntoView({ block: "center" });
      target.querySelector("input:not([type=hidden]), select, textarea, button, summary, a[href]")?.focus({ preventScroll: true });
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "/" || event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.target.closest?.("input, textarea, select, [contenteditable]")) return;
    event.preventDefault();
    input.focus();
    input.select();
  });
}

if (typeof document !== "undefined") {
  const root = document.querySelector("[data-settings-page]");
  if (root) bind(root);
}
