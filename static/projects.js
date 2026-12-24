/* Projects page: every project across machines, with the same dialog chat
   and Machines use for adding and editing (projects-ui.js). */
(() => {
  const root = document.querySelector("[data-projects-page]");
  if (!root || !window.FuseProjects) return;
  const P = window.FuseProjects;
  const grid = root.querySelector("[data-proj-grid]");
  const search = root.querySelector("[data-proj-search]");
  const machine = root.querySelector("[data-proj-machine]");
  const errorEl = root.querySelector("[data-proj-error]");
  let bundle = { projects: [], hosts: [] };
  try {
    bundle = JSON.parse(document.getElementById("projects-config").textContent || "{}");
  } catch (_) {}
  let tab = "active";
  let menu = null;

  const esc = (s) =>
    String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

  function showError(text) {
    errorEl.hidden = !text;
    errorEl.textContent = text || "";
  }

  function ago(iso) {
    const t = Date.parse(iso || "");
    if (!Number.isFinite(t)) return "";
    const s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 90) return "just now";
    if (s < 3600) return Math.round(s / 60) + "m ago";
    if (s < 86400) return Math.round(s / 3600) + "h ago";
    if (s < 86400 * 45) return Math.round(s / 86400) + "d ago";
    return new Date(t).toLocaleDateString();
  }

  const byKey = new Map();
  let rows = [];
  let frame;

  function indexBundle() {
    const hosts = new Map(bundle.hosts.map((h) => [String(h.id), h]));
    const counts = { active: 0, archived: 0 };
    byKey.clear();
    rows = bundle.projects.map((p) => {
      const hostId = String(p.host_id);
      const host = hosts.get(hostId);
      const key = `${hostId}:${p.id}`;
      const group = p.archived ? "archived" : "active";
      counts[group]++;
      byKey.set(key, p);
      const text = [p.name, p.remote_path, p.host_alias || host?.alias].join("\n").toLowerCase();
      return { p, key, host, hostId, group, text, time: p.last_active_at || p.updated_at || "", el: null };
    }).sort((a, b) => b.time.localeCompare(a.time));
    root.querySelectorAll("[data-proj-count]").forEach((el) => {
      const n = counts[el.getAttribute("data-proj-count")];
      el.textContent = n ? String(n) : "";
    });
    const current = machine.value;
    machine.innerHTML =
      `<option value="">All machines</option>` +
      bundle.hosts.map((h) => `<option value="${esc(h.id)}">${esc(h.alias)}</option>`).join("");
    machine.value = hosts.has(current) ? current : "";
    machine.hidden = bundle.hosts.length < 2;
    grid.innerHTML = HEAD;
    paint();
  }

  function machineState(host) {
    if (!host) return { cls: "", label: "" };
    if (host.online === true) return { cls: "is-on", label: "online" };
    if (host.online === false) return { cls: "is-off", label: "offline" };
    return { cls: "", label: "" };
  }

  // One Console row per project: what it is and where (name, folder), which
  // machine and whether it is up, how much work it holds, and the two
  // actions. The whole name cell opens the latest chat.
  function card({ p, key, host, time }) {
    const sessions = Number(p.sessions || 0);
    const when = ago(time);
    const alias = p.host_alias || (host && host.alias) || "machine";
    const state = machineState(host);
    const badges =
      (p.running ? '<span class="badge cool">Working</span>' : "") +
      (p.permission_mode === "read_only" ? '<span class="badge off">Read-only</span>' : "");
    return (
      `<li class="proj-row${p.archived ? " is-archived" : ""}" data-proj="${esc(key)}">` +
      `<button type="button" class="proj-open" data-proj-open="${esc(key)}" title="${p.thread_id ? "Open the latest chat" : "Start a chat"} in ${esc(p.name)}">` +
      P.icon(p, { size: 20, className: "proj-card-icon" }) +
      `<span class="proj-card-text"><span class="proj-card-title"><span class="proj-card-name">${esc(p.name)}</span>${badges}</span>` +
      `<span class="proj-card-path">${esc(p.remote_path)}</span></span></button>` +
      `<span class="proj-cell proj-host" title="${esc(alias)}${state.label ? " · " + state.label : ""}"><i class="proj-dot ${state.cls}" aria-hidden="true"></i><span>${esc(alias)}</span>${state.label ? `<span class="visually-hidden">, ${state.label}</span>` : ""}</span>` +
      `<span class="proj-cell proj-chats">${sessions ? `${sessions}<span class="proj-unit"> chat${sessions === 1 ? "" : "s"}</span>` : '<span class="proj-none">none</span>'}</span>` +
      `<span class="proj-cell proj-when">${when ? esc(when) : '<span class="proj-none">—</span>'}</span>` +
      `<span class="proj-actions">` +
      (p.archived
        ? `<button type="button" class="btn ghost sm" data-proj-restore="${esc(key)}">Unarchive</button>`
        : `<button type="button" class="btn ghost sm" data-proj-chat="${esc(key)}">New chat</button>`) +
      `<button type="button" class="proj-more" data-proj-more="${esc(key)}" aria-label="Actions for ${esc(p.name)}" aria-haspopup="menu" aria-expanded="false">` +
      `<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><circle cx="3.5" cy="8" r="1.2" fill="currentColor"/><circle cx="8" cy="8" r="1.2" fill="currentColor"/><circle cx="12.5" cy="8" r="1.2" fill="currentColor"/></svg></button>` +
      `</span></li>`
    );
  }

  const HEAD =
    '<li class="proj-row proj-head" aria-hidden="true"><span>Project</span><span>Machine</span><span>Chats</span><span>Last active</span><span></span></li>';

  const template = document.createElement("template");
  function paint() {
    closeMenu();
    cancelAnimationFrame(frame);
    const q = search.value.trim().toLowerCase();
    const hostFilter = machine.value;
    root.querySelectorAll("[data-proj-tab]").forEach((el) => {
      const on = el.getAttribute("data-proj-tab") === tab;
      el.setAttribute("aria-selected", String(on));
      el.classList.toggle("is-on", on);
    });
    const items = rows.filter((row) => {
      const match = row.group === tab && (!hostFilter || row.hostId === hostFilter) && (!q || row.text.includes(q));
      if (!match) row.el?.remove();
      return match;
    });
    if (items.length) {
      if (!grid.firstElementChild.classList.contains("proj-head")) grid.innerHTML = HEAD;
      // Filtering never reorders surviving rows. Fill the gaps in small batches
      // so the first screen is usable while the rest becomes keyboard-searchable.
      let next = grid.firstElementChild.nextElementSibling;
      let i = 0;
      function batch() {
        const end = Math.min(i + 40, items.length);
        for (; i < end; i++) {
          const row = items[i];
          if (!row.el) {
            template.innerHTML = card(row);
            row.el = template.content.firstElementChild;
          }
          if (row.el === next) next = next.nextElementSibling;
          else grid.insertBefore(row.el, next);
        }
        if (i < items.length) frame = requestAnimationFrame(batch);
      }
      batch();
      return;
    }
    let empty;
    if (!bundle.hosts.length) {
      empty = `<p>Projects live on a machine. Connect one first; it takes one command.</p><a class="btn sm" href="/hosts">Connect a machine</a>`;
    } else if (q || hostFilter) {
      empty = `<p>No projects match.</p>`;
    } else if (tab === "archived") {
      empty = `<p>Nothing archived. Archived projects keep their chats until you restore them.</p>`;
    } else {
      empty = `<p>No projects yet. A project is a folder on one of your machines that chats can work in.</p><button type="button" class="btn sm" data-proj-add>New project</button>`;
    }
    grid.innerHTML = `<li class="proj-empty">${empty}</li>`;
  }

  async function reload() {
    try {
      bundle = await P.api("/projects/api");
      showError("");
    } catch (err) {
      showError(err.message || "Could not load projects");
    }
    indexBundle();
  }

  async function startChat(p, btn) {
    if (btn) btn.disabled = true;
    try {
      const thread = await P.api("/chat/threads", {
        method: "POST",
        body: JSON.stringify({
          kind: "project",
          host_id: Number(p.host_id),
          project_id: Number(p.id),
          title: "",
          command_id: crypto.randomUUID ? crypto.randomUUID() : "p" + Date.now() + Math.random().toString(36).slice(2),
        }),
      });
      if (thread && thread.id) {
        location.href = "/chat?t=" + encodeURIComponent(thread.id);
        return;
      }
      if (btn) btn.disabled = false;
    } catch (err) {
      if (btn) btn.disabled = false;
      throw err;
    }
  }

  async function edit(p) {
    const saved = await P.openEditor({ hosts: bundle.hosts, hostId: p.host_id, project: { ...p } });
    if (saved) await reload();
  }

  async function setArchived(p, archived) {
    await P.api(`/hosts/${p.host_id}/projects/${p.id}`, { method: "PATCH", body: JSON.stringify({ archived }) });
    await reload();
  }

  async function remove(p) {
    const n = Number(p.sessions || 0);
    const what = n ? ` and its ${n === 1 ? "chat" : n + " chats"}` : "";
    const ok = await window.fuseConfirm(
      `Delete project “${p.name}”${what}? The folder on ${p.host_alias || "the machine"} is not touched. This cannot be undone.`,
      { confirmLabel: "Delete", danger: true }
    );
    if (!ok) return;
    await P.api(`/hosts/${p.host_id}/projects/${p.id}?sessions=delete`, { method: "DELETE" });
    await reload();
  }

  function closeMenu() {
    if (!menu) return;
    menu.anchor.setAttribute("aria-expanded", "false");
    menu.el.remove();
    menu = null;
  }

  function openMenu(anchor, p) {
    closeMenu();
    const el = document.createElement("div");
    el.className = "proj-menu";
    el.setAttribute("role", "menu");
    const items = [
      ["Edit project", () => edit(p)],
      ...(!p.archived ? [["Archive", () => setArchived(p, true)]] : []),
      ["Delete project", () => remove(p), true],
    ];
    items.forEach(([label, run, danger]) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.setAttribute("role", "menuitem");
      btn.textContent = label;
      if (danger) btn.className = "is-danger";
      btn.addEventListener("click", () => {
        closeMenu();
        Promise.resolve(run()).catch((err) => showError(err.message || `${label} failed`));
      });
      el.append(btn);
    });
    document.body.append(el);
    const r = anchor.getBoundingClientRect();
    const w = el.offsetWidth;
    const h = el.offsetHeight;
    let left = Math.min(window.innerWidth - w - 8, Math.max(8, r.right - w));
    let top = r.bottom + 4;
    if (top + h > window.innerHeight - 8) top = Math.max(8, r.top - h - 4);
    el.style.left = left + "px";
    el.style.top = top + "px";
    anchor.setAttribute("aria-expanded", "true");
    menu = { el, anchor };
    el.querySelector("button").focus();
  }

  document.addEventListener("click", (event) => {
    if (menu && !menu.el.contains(event.target) && !event.target.closest("[data-proj-more]")) closeMenu();
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && menu) {
      const anchor = menu.anchor;
      closeMenu();
      anchor.focus();
    }
  });
  window.addEventListener("resize", closeMenu);

  document.addEventListener("click", async (event) => {
    const add = event.target.closest("[data-proj-add]");
    const open = event.target.closest("[data-proj-open]");
    const chat = event.target.closest("[data-proj-chat]");
    const restore = event.target.closest("[data-proj-restore]");
    const more = event.target.closest("[data-proj-more]");
    const tabBtn = event.target.closest("[data-proj-tab]");
    try {
      if (add) {
        const saved = await P.openEditor({ hosts: bundle.hosts });
        if (saved) {
          tab = "active";
          await reload();
        }
      } else if (tabBtn) {
        tab = tabBtn.getAttribute("data-proj-tab") === "archived" ? "archived" : "active";
        paint();
      } else if (more) {
        const p = byKey.get(more.getAttribute("data-proj-more"));
        if (p) {
          if (menu && menu.anchor === more) closeMenu();
          else openMenu(more, p);
        }
      } else if (restore) {
        const p = byKey.get(restore.getAttribute("data-proj-restore"));
        if (p) await setArchived(p, false);
      } else if (chat) {
        if (chat.disabled) return;
        const p = byKey.get(chat.getAttribute("data-proj-chat"));
        if (p) await startChat(p, chat);
      } else if (open) {
        if (open.disabled) return;
        const p = byKey.get(open.getAttribute("data-proj-open"));
        if (!p) return;
        if (p.thread_id) location.href = "/chat?t=" + encodeURIComponent(p.thread_id);
        else await startChat(p, open);
      }
    } catch (err) {
      showError(err.message || "Request failed");
    }
  });
  search.addEventListener("input", paint);
  machine.addEventListener("change", paint);

  indexBundle();
})();
