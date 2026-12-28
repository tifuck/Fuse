// History list rendering, tabs, search.
import { S, draftKey } from '../state.js';
import { escapeHtml } from '../core.js';

function runningFirst(a, b) {
  const ra = Number(Boolean(a.running));
  const rb = Number(Boolean(b.running));
  if (ra !== rb) return rb - ra;
  return String(b.updated_at).localeCompare(String(a.updated_at));
}

function pinnedFirst(a, b) {
  return (Number(a.pin_order) || 0) - (Number(b.pin_order) || 0);
}

// Pinned rows leave the timeline for their own section at the top, in the
// order drag-and-drop wrote. Everything else keeps the running-first order.
function splitPinned(items) {
  return {
    pinned: items.filter((item) => item.pinned).sort(pinnedFirst),
    rest: items.filter((item) => !item.pinned),
  };
}

// Page the ordered inputs, not the sync lists or the theme's blocks. Pins,
// drafts and live/current rows stay in place without spending the page budget.
const PAGE_SIZE = 80;
function historyPage(items, limit, currentId, keep) {
  if (items.length <= limit) return items;
  const required = keep || ((item) => item.pinned || item.running || item.waiting ||
    item.draft !== undefined || item.id === currentId);
  let used = 0;
  return items.filter((item) => required(item) || used++ < limit);
}

// A query's distinct words, lowercased, as the server reads it
// (chat_threads.search_words): a hit holds every one, in any order.
const SEARCH_WORDS = 8;
function searchWords(query) {
  return [...new Set(String(query || "").toLowerCase().split(/\s+/).filter(Boolean))].slice(0, SEARCH_WORDS);
}

const shownText = (item) => [item.title, item.project_name, item.host_alias].join(" ").toLowerCase();
const projectText = (item) => [item.name, item.host_alias, item.remote_path].join(" ").toLowerCase();

// The chats a search shows, best first: more of the words in a row's title,
// project or host, then newest. The server's hits once they answer this query
// (`active` is the query they answer); until then every known row whose
// title, project or host holds all the words, plus the last hits that still
// hold them in what they show, so typing never drops a row the answer keeps.
function searchMatches(query, { active, hits, rows }) {
  const words = searchWords(query);
  let items = hits;
  if (active !== words.join(" ")) {
    const seen = new Set();
    items = [];
    const take = (item, text) => {
      if (seen.has(item.id) || !words.every((word) => text.includes(word))) return;
      seen.add(item.id);
      items.push(item);
    };
    hits.forEach((item) => take(item, shownText(item) + " " + String(item.snippet || "").toLowerCase()));
    rows.forEach((item) => take(item, shownText(item)));
  }
  const score = new Map(items.map((item) => [item, words.filter((word) => shownText(item).includes(word)).length]));
  return [...items].sort((a, b) => score.get(b) - score.get(a) || String(b.updated_at).localeCompare(String(a.updated_at)));
}

// Sorts unsent drafts above every dated row.
const DRAFT_AT = "9999-12-31T00:00:00Z";

// Stands in for each row while the theme lays out the list, and parts rows
// drawn in one batch. Escaped text can never contain it.
const ROW_MARK = "<!--row-->";

function rowKey(block) {
  const { item } = block;
  if (block.type === "project") return `project:${item.host_id}:${item.id}`;
  return block.type === "draft" ? `draft:${item.draft}` : `thread:${item.id}`;
}

// Only theme inputs, not the whole sync record. The key covers the IDs,
// refreshAgeChips owns age.text, and the icon is already a string (often SVG).
function rowSignature({ item, row }) {
  const age = row.age;
  return JSON.stringify([
    item.title, item.snippet, item.pinned, item.schedule_id, item.project_color,
    item.name, item.host_alias, item.remote_path, item.thread_id, item.color,
    row.on, row.project, row.running, row.unread, row.grouped, row.title, row.waiting,
    row.chip, row.meta, row.archived, row.spin, age?.at, age?.unread, age?.title,
  ]) + (row.icon || "");
}

// The list as the theme lays it out, in its order: each row keyed by what it
// is and signed by everything it is drawn from, and the markup the theme puts
// between rows (headings, separators) keyed by that markup. No row is drawn
// until its draw() is called.
function listUnits(blocks, historyListHtml) {
  const rows = [];
  const between = historyListHtml(blocks, (block, draw) => { rows.push({ block, draw }); return ROW_MARK; }).split(ROW_MARK);
  const units = [];
  between.forEach((html, k) => {
    if (html) units.push({ key: "html:" + html, sig: "", draw: () => html });
    if (k < rows.length) units.push({ key: rowKey(rows[k].block), sig: rowSignature(rows[k].block), draw: rows[k].draw });
  });
  return units;
}

// Indexes (into seq) of one longest increasing run of seq's non-negative values.
function longestRun(seq) {
  const tails = [];
  const prev = new Array(seq.length).fill(-1);
  seq.forEach((v, i) => {
    if (v < 0) return;
    let lo = 0;
    let hi = tails.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (seq[tails[mid]] < v) lo = mid + 1;
      else hi = mid;
    }
    if (lo > 0) prev[i] = tails[lo - 1];
    tails[lo] = i;
  });
  const keep = new Set();
  for (let i = tails.length ? tails[tails.length - 1] : -1; i >= 0; i = prev[i]) keep.add(i);
  return keep;
}

// A pinned row being dragged moves with the finger instead of scrolling the
// list. Only pinned rows listen, so no other scroll waits on the page.
function vetoPinScroll(event) {
  if (S.pinDrag && S.pinDrag.dragging) event.preventDefault();
}

function historyIcons() {
  return {
    folder:
      '<svg class="chat-history-glyph" viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M2.6 4.7h3.2l1.1 1.4H13.4v6.4H2.6z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>',
    chat:
      '<svg class="chat-history-glyph" viewBox="0 0 16 16" width="13" height="13" aria-hidden="true"><path d="M3.2 3.6h9.6v7.2H6.4L3.2 13.4z" fill="none" stroke="currentColor" stroke-width="1.3" stroke-linejoin="round"/></svg>',
  };
}

export function createRender(ctx) {
  const { composer, net, overlays, projects, spinners, sync, threads, ui } = ctx;
  // What the list shows, in order: each unit (listUnits) with its nodes. A
  // unit drawn from the same thing again keeps its nodes, so hover, focus and
  // a live spinner carry over.
  let paintedUnits = [];
  // Rows rewritten outside a paint (rename); the next paint redraws them.
  const forgotten = new WeakSet();
  let historyFrame = 0;
  let pageScope = "";
  let limit = PAGE_SIZE;
  let remaining = 0;
  let more;
  let focusNext = false;

  function page(items, keep) {
    const shown = historyPage(items, limit, S.currentId, keep);
    remaining += items.length - shown.length;
    return shown;
  }

  function moreButton() {
    if (!more) {
      more = document.createElement("button");
      more.type = "button";
      more.dataset.historyMore = "";
      // Reuse the theme's sidebar action styling, without its archive hooks.
      more.className = S.archivedBtn?.className || "";
      more.classList.remove("is-on");
      more.style.flexShrink = "0";
      more.addEventListener("click", () => {
        if (Date.now() < S.pinDragClickBlock) return;
        limit += PAGE_SIZE;
        focusNext = true;
        renderHistory();
      });
    }
    setText(more, `Show more (${remaining} remaining)`);
    return more;
  }

  // The chrome is synced on every history paint (typing a draft paints):
  // only a change is written. Even a same-value write is a mutation, and the
  // tabs' aria-selected wakes app.js's tablist observer, which rewrites the
  // list's role and aria-labelledby.
  const setAttr = (el, key, value) => { if (el.getAttribute(key) !== value) el.setAttribute(key, value); };
  const setText = (el, text) => { if (el.textContent !== text) el.textContent = text; };
  const setHidden = (el, hidden) => { if (el.hidden !== hidden) el.hidden = hidden; };

    function providerLogo(type) {
    const src = S.logoByType.get(type) || "/static/icon.svg";
    return `<img class="provider-logo" src="${escapeHtml(src)}" alt="" aria-hidden="true" draggable="false">`;
  }

    function setHistoryTab(tab, opts) {
    const next = tab === "projects" ? "projects" : "chats";
    const persist = !opts || opts.persist !== false;
    const silent = Boolean(opts && opts.silent);
    const changed = next !== S.historyTab;
    if (changed) S.showArchived = false;
    S.historyTab = next;
    if (persist) {
      try { localStorage.setItem(S.STORE_TAB, next); } catch (_) {}
    }
    syncHistoryChrome();
    if (silent) return;
    renderHistory();
    // The new tab's list fades up into place, once per switch.
    if (changed && S.historyList && !S.reduceMotion.matches) {
      S.historyList.animate([{ opacity: 0, translate: "0 3px" }, { opacity: 1, translate: "0 0" }], { duration: 200, easing: "cubic-bezier(0.2, 0, 0, 1)" });
    }
  }

    function syncHistoryChrome(painting = false) {
    S.root.querySelectorAll("[data-history-tab]").forEach((btn) => {
      const on = btn.getAttribute("data-history-tab") === S.historyTab;
      setAttr(btn, "aria-selected", String(on));
      btn.classList.toggle("is-on", on);
    });
    syncHistoryUnread();
    if (!painting) spinners.syncRunSpinners();
    const heading = S.root.querySelector("[data-history-heading]");
    if (heading) setText(heading, S.historyTab === "projects" ? "Projects" : "Chats");
    const newLabel = S.root.querySelector("[data-chat-new-label]");
    const newBtn = S.root.querySelector("[data-chat-new]");
    const projectLabel = S.historyTab === "projects";
    const newText = projectLabel ? "New project session" : "New chat";
    if (newLabel) setText(newLabel, newText);
    if (newBtn) {
      setAttr(newBtn, "aria-label", newText);
      if (newBtn.title !== newText) newBtn.title = newText;
      if (projectLabel) setAttr(newBtn, "aria-haspopup", "dialog");
      else newBtn.removeAttribute("aria-haspopup");
    }
    const filterBtn = S.root.querySelector("[data-project-filter-toggle]");
    if (filterBtn) {
      setHidden(filterBtn, S.historyTab !== "projects" || Boolean(S.historyQuery.trim()) || S.showArchived);
    }
    projects.syncProjectFilter();
    composer.syncComposer();
  }

    // Unread counts for the tab switch: a finished conversation badges its
  // tab so the other tab's results are visible before switching.
  function syncHistoryUnread() {
    const counts = { chats: 0, projects: 0 };
    S.threads.forEach((item) => {
      if (!item.unread || item.id === S.currentId) return;
      counts[item.kind === "project" ? "projects" : "chats"] += 1;
    });
    S.root.querySelectorAll("[data-history-tab]").forEach((btn) => {
      const tab = btn.getAttribute("data-history-tab");
      const badge = btn.querySelector("[data-history-unread]");
      if (!badge) return;
      const count = counts[tab] || 0;
      setHidden(badge, count === 0 || tab === S.historyTab);
      setText(badge, count > 9 ? "9+" : String(count));
    });
  }

    // Archived threads belong to the tab of their kind: project sessions under
  // Projects, everything else under Chats.
  function archivedForTab() {
    const projectTab = S.historyTab === "projects";
    return S.archivedThreads.filter((item) => (item.kind === "project") === projectTab);
  }

    function archivedProjects() {
    return S.historyTab === "projects" ? S.projects.filter((item) => item.archived) : [];
  }

    function searchHits() {
    return searchMatches(S.historyQuery, {
      active: S.searchActiveQuery,
      hits: [...S.searchThreads, ...S.searchArchived],
      rows: [...S.threads, ...S.archivedThreads],
    });
  }

    function filteredHistory() {
    if (searchWords(S.historyQuery).length) return searchHits();
    const source = S.showArchived ? archivedForTab() : S.threads.filter((item) => item.kind !== "project");
    return [...source].sort(runningFirst);
  }

    // Rows are data; the theme draws them (ui.historyListHtml).
  function threadBlock(item, grouped = false) {
    const project = item.kind === "project";
    const running = spinners.threadIsRunning(item);
    const unread = Boolean(item.unread) && item.id !== S.currentId;
    let title = item.title || "New chat";
    if (project && item.project_name && title === item.project_name) title = "New chat";
    return { type: "thread", item, row: {
      on: item.id === S.currentId, project, running, unread, grouped, title,
      waiting: Boolean(item.waiting),
      chip: searchingChip(item),
      meta: project && !grouped ? { name: item.project_name || "Project", host: item.host_alias || "" } : null,
      spin: "h-" + item.id,
      age: spinners.ageInfo(item, unread),
      icon: project ? projects.projectIcon({ color: item.project_color, logo_url: item.project_logo_url }) : "",
    } };
  }

    // Unsent new chats that have text or files in their box (null key: a
  // plain chat, "p:<host>:<project>": a project session). They live only in
  // this tab, like every other draft.
  function draftItems(projectTab) {
    const items = [];
    new Set([...S.drafts.keys(), ...S.draftFiles.keys()]).forEach((key) => {
      if (projectTab ? !String(key).startsWith("p:") : key !== null) return;
      const text = String(S.drafts.get(key) || "").trim();
      if (!text && !(S.draftFiles.get(key) || []).length) return;
      const title = text.split("\n")[0] || "Attachment";
      if (key === null) {
        items.push({ draft: "", title, updated_at: DRAFT_AT });
        return;
      }
      const [, hostId, projectId] = key.split(":");
      const info = projects.resolveProjectInfo(hostId, projectId);
      if (!info) return;
      items.push({
        draft: key, title, kind: "project", updated_at: DRAFT_AT,
        host_id: info.host_id, project_id: info.project_id, project_name: info.project_name,
        host_alias: info.host_alias, project_color: info.color, project_logo_url: info.logo_url,
      });
    });
    return items;
  }

    function draftBlock(item, grouped = false) {
    const project = item.kind === "project";
    return { type: "draft", item, row: {
      on: !S.currentId && (draftKey() ?? "") === item.draft, project, grouped,
      meta: project && !grouped ? { name: item.project_name || "Project", host: item.host_alias || "" } : null,
      icon: project ? projects.projectIcon({ color: item.project_color, logo_url: item.project_logo_url }) : "",
    } };
  }

    function sessionBlock(item, grouped = false) {
    return item.draft === undefined ? threadBlock(item, grouped) : draftBlock(item, grouped);
  }

  const kicker = (text) => ({ type: "kicker", text });
  const empty = (text) => ({ type: "empty", text });
  const SEP = { type: "sep" };

    function draftMenu(anchor, key, at) {
    overlays.showPop(anchor, [{
      label: "Discard draft",
      danger: true,
      run: () => {
        const slot = key || null;
        S.drafts.delete(slot);
        S.draftFiles.delete(slot);
        if (!S.currentId && draftKey() === slot) {
          S.input.value = "";
          S.pendingAttachments = [];
          composer.renderAttachList();
          composer.resizeInput();
          composer.syncEmptyComposer();
        }
        renderHistory();
      },
    }], at);
  }

    function searchingChip(item) {
    const searching = Boolean(S.historyQuery.trim());
    if (!searching) return "";
    if (item.archived) return "Archived";
    if (item.pinned) return "Pinned";
    return "";
  }

    function syncHistoryFooter() {
    // A repaint replaced the row nodes; put the open menu's flag back.
    if (S.popRowKey && S.historyList) {
      const [attr, key] = S.popRowKey;
      for (const el of S.historyList.querySelectorAll("[data-history-item]")) {
        if (el.getAttribute(attr) === key) {
          el.classList.add("is-menu");
          el.querySelector("[data-row-more]")?.setAttribute("aria-expanded", "true");
          break;
        }
      }
    }
    const footer = S.root.querySelector("[data-history-footer]");
    if (!footer) return;
    setHidden(footer, false);
  }

    // Every caller in a frame shares one paint.
  function renderHistory() {
    if (!S.historyList || historyFrame) return;
    historyFrame = requestAnimationFrame(() => {
      historyFrame = 0;
      drawHistory();
      spinners.syncRunSpinners();
    });
  }

    // A row rewritten outside a paint (rename) is redrawn by the next one.
  function forgetRow(row) {
    forgotten.add(row);
  }

    function drawHistory() {
    if (!S.historyList) return;
    if (S.renaming) return;
    // A repaint would rebuild the nodes under an active pin drag; the drop
    // handler re-renders from the saved order.
    if (S.pinDrag && S.pinDrag.dragging) return;
    const searching = Boolean(S.historyQuery.trim());
    syncHistoryChrome(true);
    const scope = searching ? `search:${S.historyQuery.trim()}` : S.showArchived ? `archive:${S.historyTab}`
      : S.historyTab === "projects" ? `projects:${S.projectSort}:${S.projectFilter}` : "chats";
    if (scope !== pageScope) {
      pageScope = scope;
      limit = PAGE_SIZE;
      focusNext = false;
    }
    remaining = 0;
    if (S.historyKicker) {
      if (searching || S.showArchived) {
        setText(S.historyKicker, searching ? "Results" : "Archived");
        setHidden(S.historyKicker, false);
      } else {
        setHidden(S.historyKicker, true);
      }
    }
    const archived = archivedForTab();
    const shelvedProjects = archivedProjects();
    if (S.archivedBtn) {
      // Until the archive list is loaded, the counts the sync carried stand in for it.
      const shelved = S.archiveLoaded || !S.archivedCounts ? archived.length : Number(S.archivedCounts[S.historyTab === "projects" ? "project" : "chat"]) || 0;
      setHidden(S.archivedBtn, searching || (shelved === 0 && shelvedProjects.length === 0 && !S.showArchived));
      S.archivedBtn.classList.toggle("is-on", S.showArchived);
      setAttr(S.archivedBtn, "aria-pressed", String(S.showArchived));
      const label = S.archivedBtn.querySelector("[data-history-archived-label]");
      const count = S.archivedBtn.querySelector("[data-history-archived-count]");
      if (label) setText(label, S.showArchived ? (S.historyTab === "projects" ? "Back to projects" : "Back to chats") : "Archived");
      if (label && S.archivedBtn.title !== label.textContent) S.archivedBtn.title = label.textContent;
      if (count) setText(count, S.showArchived ? "" : String(shelved + shelvedProjects.length));
    }
    if (searching) {
      const words = searchWords(S.historyQuery);
      const nativeHits = S.searchActiveQuery === words.join(" ")
        ? S.searchProjects
        : S.projects.filter((item) => words.every((word) => projectText(item).includes(word)));
      const chats = searchHits();
      const threadProjectKeys = new Set(
        chats.filter((item) => item.kind === "project").map((item) => projects.projectKey(item.host_id, item.project_id))
      );
      const unusedHits = nativeHits.filter((item) => !threadProjectKeys.has(projects.projectKey(item.host_id, item.id)));
      const blocks = page(chats).map((item) => threadBlock(item));
      if (unusedHits.length) {
        if (chats.length) blocks.push(kicker("Projects"));
        blocks.push(...projects.projectBlocks(unusedHits, page));
      }
      paint(blocks.length ? blocks : [empty("No chats or projects match.")]);
      return;
    }
    if (S.showArchived) {
      const blocks = [];
      if (shelvedProjects.length) {
        blocks.push(kicker("Projects"), ...projects.projectBlocks(shelvedProjects, page));
        if (archived.length) blocks.push(kicker("Sessions"));
      }
      blocks.push(...page(archived).map((item) => threadBlock(item)));
      paint(blocks.length ? blocks : [empty(S.historyTab === "projects" ? "No archived projects or sessions." : "No archived chats.")]);
      return;
    }
    if (S.historyTab === "projects") {
      const sessions = page(projects.projectSessionList(draftItems(true)));
      const { pinned, rest } = splitPinned(sessions);
      if (!sessions.length) {
        paint([empty("No project sessions yet. Use New project session to start one.")]);
        return;
      }
      const blocks = [];
      if (pinned.length) blocks.push(kicker("Pinned"), ...pinned.map((item) => threadBlock(item)), ...(rest.length ? [SEP] : []));
      // Drafts sit directly under the pinned section, above running rows and every group.
      blocks.push(...rest.filter((item) => item.draft !== undefined).map((item) => sessionBlock(item)));
      const sessionRows = rest.filter((item) => item.draft === undefined);
      if (S.projectSort === "project") {
        projects.groupedProjectSessions(sessionRows).forEach((group) => {
          blocks.push({ type: "group", name: group.name, host: group.host, color: group.icon.color, icon: projects.projectIcon(group.icon) });
          blocks.push(...group.items.map((item) => sessionBlock(item, true)));
        });
      } else {
        blocks.push(...sessionRows.map((item) => threadBlock(item)));
      }
      paint(blocks);
      return;
    }
    const items = page(filteredHistory());
    const drafts = draftItems(false).map((item) => draftBlock(item));
    if (!items.length && !drafts.length && !S.historyLoaded) {
      paint([{ type: "loading" }]);
    } else if (!items.length && !drafts.length) {
      paint([empty("No chats yet.")]);
    } else {
      const { pinned, rest } = splitPinned(items);
      // Pinned first, then drafts (they out-sort every dated row), then the
      // timeline: a newly updated chat never climbs above a draft.
      paint([
        ...(pinned.length ? [kicker("Pinned"), ...pinned.map((item) => threadBlock(item)), ...(rest.length || drafts.length ? [SEP] : [])] : []),
        ...drafts,
        ...rest.map((item) => threadBlock(item)),
      ]);
    }
  }

    // Draws only the units that are new or changed, in one parse, and moves
  // the rest into place: a paint where nothing changed touches no node.
  function paint(blocks) {
    const list = S.historyList;
    const units = listUnits(blocks, ui.historyListHtml);
    const usable = (unit) => unit.nodes.every((node) => node.parentNode === list && !forgotten.has(node));
    // Units unchanged in their place keep their nodes at once; from the first
    // difference on, the rest find theirs by key.
    let same = 0;
    for (const old of paintedUnits) {
      const unit = units[same];
      if (!unit || unit.key !== old.key || unit.sig !== old.sig || !usable(old)) break;
      unit.nodes = old.nodes;
      same += 1;
    }
    const spare = new Map();
    for (const unit of paintedUnits.slice(same)) {
      if (!usable(unit)) continue;
      if (!spare.has(unit.key)) spare.set(unit.key, []);
      spare.get(unit.key).push(unit);
    }
    const fresh = [];
    for (const unit of units.slice(same)) {
      const old = spare.get(unit.key)?.shift();
      if (old && old.sig === unit.sig) unit.nodes = old.nodes;
      else fresh.push(unit);
    }
    if (fresh.length) {
      const tpl = document.createElement("template");
      tpl.innerHTML = fresh.map((unit) => unit.draw()).join(ROW_MARK);
      let k = 0;
      fresh.forEach((unit) => { unit.nodes = []; });
      for (const node of tpl.content.childNodes) {
        if (node.nodeType === Node.ELEMENT_NODE) {
          fresh[k].nodes.push(node);
          if (node.hasAttribute("data-pinned")) node.addEventListener("touchmove", vetoPinScroll, { passive: false });
        } else if (node.nodeType === Node.COMMENT_NODE && node.data === "row") k += 1;
      }
    }
    const firstNew = focusNext && fresh.find((unit) => unit.nodes[0]?.hasAttribute("data-history-item"));
    focusNext = false;
    paintedUnits = units;
    const next = units.flatMap((unit) => unit.nodes);
    if (remaining) next.push(moreButton());
    const kids = list.childNodes;
    if (!fresh.length && next.length === kids.length && next.every((node, i) => kids[i] === node)) return;
    // Drop what goes, then move only the nodes outside the longest run
    // already in order.
    const keep = new Set(next);
    [...kids].forEach((node) => { if (!keep.has(node)) node.remove(); });
    const at = new Map([...kids].map((node, i) => [node, i]));
    const stay = longestRun(next.map((node) => at.get(node) ?? -1));
    let ref = null;
    for (let i = next.length - 1; i >= 0; i -= 1) {
      if (!stay.has(i)) list.insertBefore(next[i], ref);
      ref = next[i];
    }
    syncHistoryFooter();
    if (firstNew) firstNew.nodes[0].querySelector("[data-row-open]")?.focus();
  }

    function resetSearchLists() {
    window.clearTimeout(S.searchTimer);
    if (searchRead) searchRead.abort();
    searchRead = null;
    S.searchGen += 1;
    S.searchActiveQuery = "";
    S.searchThreads = [];
    S.searchArchived = [];
    S.searchProjects = [];
  }

    function setSearchOpen(open) {
    const top = S.root.querySelector("[data-history-top]");
    const row = S.root.querySelector("[data-history-row]");
    if (!top || !row || !S.historySearch || !S.searchToggle) return;
    const was = S.searchOpen;
    S.searchOpen = open;
    top.classList.toggle("is-searching", open);
    S.searchToggle.setAttribute("aria-expanded", String(open));
    if (open && !was) overlays.overlayPush("search");
    else if (!open && was) overlays.overlayDrop("search");
    if (open) {
      row.hidden = false;
      S.historySearch.focus();
      S.historySearch.select();
    } else {
      row.hidden = true;
      if (S.historyQuery) {
        S.historyQuery = "";
        S.historySearch.value = "";
        resetSearchLists();
        renderHistory();
      }
      S.searchToggle.focus({ preventScroll: true });
    }
  }

    let searchRead = null;
    let searchLater = 0;

    // `later`: something that can only move content matches (a run writing
  // messages). Worth one refresh every few seconds, not one per thread event.
  function queueSearch(later = false) {
    if (later === true) {
      if (!searchLater) searchLater = window.setTimeout(() => { searchLater = 0; queueSearch(); }, 5000);
      return;
    }
    window.clearTimeout(searchLater);
    searchLater = 0;
    window.clearTimeout(S.searchTimer);
    if (searchRead) searchRead.abort();
    searchRead = null;
    const gen = ++S.searchGen;
    const q = searchWords(S.historyQuery).join(" ");
    if (!q) {
      resetSearchLists();
      renderHistory();
      return;
    }
    S.searchTimer = window.setTimeout(async () => {
      const read = searchRead = new AbortController();
      try {
        const data = await net.api("/chat/threads?q=" + encodeURIComponent(q), { signal: read.signal });
        if (gen !== S.searchGen) return;
        S.searchActiveQuery = q;
        S.searchThreads = data.threads || [];
        S.searchArchived = data.archived || [];
        S.searchProjects = data.projects || [];
        renderHistory();
      } catch (error) {
        if (gen === S.searchGen) sync.showFailure("Could not search chats", error);
      }
    }, 250);
  }

    async function refreshThreads() {
    const before = S.cursor;
    const data = await net.api("/chat/threads");
    if (S.cursor !== before) return;
    const prior = threads.threadById(S.currentId);
    S.historyLoaded = true;
    S.threads = data.threads || [];
    S.archivedThreads = data.archived || [];
    S.archiveLoaded = true;
    spinners.noteServerRunning(S.threads);
    spinners.noteServerRunning(S.archivedThreads);
    if (Array.isArray(data.projects)) projects.acceptProjects(data.projects, { silent: true });
    threads.syncThreadList(prior);
  }

  return {
    draftMenu,
    filteredHistory,
    forgetRow,
    providerLogo,
    queueSearch,
    refreshThreads,
    renderHistory,
    resetSearchLists,
    setHistoryTab,
    setSearchOpen,
    syncHistoryChrome,
    historyIcons,
    runningFirst,
  };
}

export { historyIcons, historyPage, listUnits, longestRun, runningFirst, searchMatches };
