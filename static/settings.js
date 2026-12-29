/* Settings page: saves password, chat defaults and coding-agent switches
   through the same JSON endpoints chat and Machines use. Alerts reuse the
   notifications.js toggle; this only mirrors its state into a label. */
(() => {
  const root = document.querySelector("[data-settings-page]");
  if (!root) return;

  const csrf = () => document.querySelector('meta[name="csrf-token"]')?.content || "";

  function confirmed(path, data, body) {
    if (!data || typeof data !== "object" || Array.isArray(data)) return false;
    if (path === "/chat/context") {
      return Number.isSafeInteger(data.revision) && data.revision === body.expected_revision + 1 &&
        typeof data.instructions === "string" && data.instructions === (body.instructions.trim() || data.default_instructions) &&
        data.profile === body.profile.trim() && Object.keys(body).every((key) =>
          ["instructions", "profile", "expected_revision", "command_id"].includes(key) || data[key] === body[key]);
    }
    if (path === "/hosts/settings" || path === "/settings/cleanup") {
      return Object.keys(body).every((key) => data[key] === body[key]);
    }
    if (path.startsWith("/settings/web")) return Array.isArray(data.groups);
    if (path.endsWith("/reveal")) return typeof data.value === "string";
    if (path.startsWith("/settings/secrets")) return Array.isArray(data.items);
    return data.ok === true;
  }

  async function api(path, method, body) {
    const res = await fetch(path, {
      method,
      signal: AbortSignal.timeout(30000),
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "application/json", "X-CSRF-Token": csrf() },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => null);
    if (!res.ok) {
      const err = new Error((typeof data?.detail === "string" && data.detail) || "Could not save. Try again.");
      err.status = res.status;
      throw err;
    }
    if (!confirmed(path, data, body)) throw new Error("Incomplete response. Check the saved settings before retrying.");
    return data;
  }

  async function saveContext(body) {
    try {
      return await api("/chat/context", "PUT", body);
    } catch (err) {
      if (err.status && err.status < 500) throw err;
      // A lost response may follow a commit. Never adopt another tab's revision.
      const current = await fetch("/chat/context", { cache: "no-store", signal: AbortSignal.timeout(10000) })
        .then((res) => res.ok ? res.json() : null).catch(() => null);
      if (confirmed("/chat/context", current, body)) return current;
      throw new Error("Could not confirm the save. Copy your changes before reloading.");
    }
  }

  function status(el, text, kind) {
    el.textContent = text;
    el.classList.toggle("is-ok", kind === "ok");
    el.classList.toggle("is-fault", kind === "fault");
  }

  async function run(form, out, work) {
    const btn = form.querySelector('button[type="submit"]');
    if (btn) btn.disabled = true;
    status(out, "Saving…");
    try {
      const done = await work();
      status(out, done, "ok");
      setTimeout(() => { if (out.textContent === done) status(out, ""); }, 4000);
    } catch (err) {
      status(out, err.message, "fault");
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  // Forms without a Save button save on every change, one save at a time,
  // and the row that changed says how it went.
  function autosave(form, work) {
    let queue = Promise.resolve();
    const save = (target) => {
      const row = target.closest?.(".set-row") || form;
      let out = row.querySelector(".set-status");
      if (!out) {
        out = document.createElement("span");
        out.className = "set-status";
        out.setAttribute("role", "status");
        (row.querySelector(".set-control") || row).append(out);
      }
      queue = queue.then(() => run(form, out, work));
    };
    form.addEventListener("change", (event) => save(event.target));
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      save(form.contains(document.activeElement) ? document.activeElement : form);
    });
    return save;
  }

  const pw = root.querySelector("[data-password-form]");
  pw?.addEventListener("submit", (event) => {
    event.preventDefault();
    const out = pw.querySelector("[data-password-status]");
    const f = pw.elements;
    if (f.new_password.value !== f.confirm_password.value) {
      status(out, "New passwords do not match.", "fault");
      return;
    }
    run(pw, out, async () => {
      // Other devices' alerts end with their sessions; this one keeps its own.
      const reg = await navigator.serviceWorker?.getRegistration("/").catch(() => null);
      const sub = reg?.pushManager ? await reg.pushManager.getSubscription().catch(() => null) : null;
      await api("/account/password", "POST", {
        old_password: f.old_password.value,
        new_password: f.new_password.value,
        keep_endpoint: sub ? sub.endpoint : "",
      });
      pw.reset();
      return "Password changed.";
    });
  });

  // Chat defaults carry a revision so a save from here cannot silently
  // overwrite an edit made in the chat Context sheet meanwhile.
  let revision = Number(root.dataset.contextRevision) || 0;
  const ctx = root.querySelector("[data-context-form]");
  const saveCtx = ctx && autosave(ctx, async () => {
    const sentInstructions = ctx.elements.instructions.value;
    const sentProfile = ctx.elements.profile.value;
    try {
      const data = await saveContext({
        instructions: sentInstructions,
        profile: sentProfile,
        recaps: ctx.elements.recaps.checked,
        ...(ctx.elements.artifacts ? { artifacts: ctx.elements.artifacts.checked } : {}),
        ...(ctx.elements.memory_mode ? { memory_mode: ctx.elements.memory_mode.value } : {}),
        ...(ctx.elements.pick_model ? { pick_model: ctx.elements.pick_model.checked } : {}),
        ...(ctx.elements.suggestions ? { suggestions: ctx.elements.suggestions.checked } : {}),
        ...(ctx.elements.compact_at ? { compact_at: ctx.elements.compact_at.value === "" ? null : Number(ctx.elements.compact_at.value) } : {}),
        expected_revision: revision,
        command_id: `settings-${Date.now()}-${Math.random().toString(36).slice(2)}`,
      });
      revision = data.revision;
      if (ctx.elements.instructions.value === sentInstructions) ctx.elements.instructions.value = data.instructions;
      if (ctx.elements.profile.value === sentProfile) ctx.elements.profile.value = data.profile;
      return "Saved.";
    } catch (err) {
      if (err.status === 409) throw new Error("Changed in another window. Reload to see the latest before saving.");
      throw err;
    }
  });

  // The Memory section's mode select belongs to the Chat defaults form (its
  // form attribute), but its change events do not bubble through that form.
  const memMode = root.querySelector("[data-memory-mode]");
  memMode?.addEventListener("change", () => saveCtx(memMode));

  const memAdd = root.querySelector("[data-memory-add]");
  if (memAdd) {
    const out = memAdd.querySelector(".set-status");
    memAdd.addEventListener("submit", (event) => {
      event.preventDefault();
      run(memAdd, out, async () => {
        const projectId = memAdd.elements.project_id.value;
        await api("/settings/memories", "POST", {
          name: memAdd.elements.name.value,
          type: memAdd.elements.type.value,
          description: memAdd.elements.description.value,
          body: memAdd.elements.body.value,
          ...(projectId ? { project_id: Number(projectId) } : {}),
        });
        location.hash = "memory";
        location.reload();
        return "Added.";
      });
    });
  }

  root.querySelectorAll("[data-memory-form]").forEach((form) => {
    const row = form.closest("[data-memory-id]");
    const id = row.getAttribute("data-memory-id");
    const out = form.querySelector(".set-status");
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      run(form, out, async () => {
        const res = await api(`/settings/memories/${id}`, "PUT", {
          type: form.elements.type.value,
          description: form.elements.description.value,
          body: form.elements.body.value,
          expected_updated_at: row.dataset.memoryUpdated || "",
        });
        if (res && res.updated_at) row.dataset.memoryUpdated = res.updated_at;
        const desc = form.elements.description.value.trim().replace(/\s+/g, " ");
        row.querySelector("[data-memory-kind]").textContent = `${form.elements.type.value} / ${row.dataset.memoryScope}`;
        row.querySelector("[data-memory-about]").textContent = desc;
        return "Saved.";
      });
    });
    form.querySelector("[data-memory-delete]").addEventListener("click", async () => {
      if (!(await window.fuseConfirm("Delete this memory? Future turns will no longer load it from memory (past chat messages and backups are unchanged).", { confirmLabel: "Delete", danger: true }))) return;
      try {
        const stamp = encodeURIComponent(row.dataset.memoryUpdated || "");
        await api(`/settings/memories/${id}?expected_updated_at=${stamp}`, "DELETE");
        row.remove();
        if (!root.querySelector("[data-memory-id]")) root.querySelector("[data-memory-empty]").hidden = false;
      } catch (err) {
        status(out, err.message, "fault");
      }
    });
  });

  const secrets = root.querySelector("[data-secrets]");
  if (secrets) {
    // Every change redraws the list from the server: reload onto this section.
    const again = () => { location.hash = "secrets"; location.reload(); };
    const act = async (out, work) => {
      try { await work(); again(); } catch (err) { status(out, err.message, "fault"); }
    };
    secrets.querySelectorAll("[data-secrets-switch]").forEach((box) => box.addEventListener("change", () => {
      const out = secrets.querySelector("[data-secrets-status]");
      act(out, () => api("/settings/secrets", "POST", { [box.getAttribute("data-secrets-switch")]: box.checked }));
    }));
    const add = secrets.querySelector("[data-secrets-add]");
    add.addEventListener("submit", (event) => {
      event.preventDefault();
      const out = add.querySelector("[data-secrets-status]");
      act(out, async () => {
        await api("/settings/secrets", "POST", { label: add.elements.label.value, value: add.elements.value.value, env: add.elements.env.checked });
        add.reset();
      });
    });
    secrets.querySelector("[data-secrets-reset]")?.addEventListener("click", async () => {
      if (!(await window.fuseConfirm("Reset secret protection? Every saved value is forgotten, and chats that hold a stand-in will no longer get the real value.", { confirmLabel: "Reset", danger: true }))) return;
      act(secrets.querySelector("[data-secrets-status]"), () => api("/settings/secrets", "DELETE"));
    });
    secrets.querySelectorAll("[data-secret-id]").forEach((row) => {
      const id = Number(row.getAttribute("data-secret-id"));
      const out = row.querySelector(".set-status");
      row.querySelector("[data-secret-set]")?.addEventListener("change", (event) => {
        act(out, () => api("/settings/secrets", "POST", { id, protected: event.target.checked }));
      });
      const show = row.querySelector("[data-secret-show]");
      const field = row.querySelector("[data-secret-value]");
      const dots = field?.value;
      show?.addEventListener("click", async () => {
        const label = show.getAttribute("aria-label").replace(/^(Show|Hide)/, "");
        const set = (open, value) => {
          // The field keeps its size whatever it holds; a long value scrolls inside it.
          field.value = value;
          field.scrollLeft = 0;
          show.setAttribute("aria-pressed", String(open));
          show.setAttribute("aria-label", (open ? "Hide" : "Show") + label);
          show.title = open ? "Hide value" : "Show value";
        };
        if (show.getAttribute("aria-pressed") === "true") return set(false, dots); // the value leaves the page
        show.disabled = true;
        try {
          set(true, (await api(`/settings/secrets/${id}/reveal`, "POST", {})).value);
          status(out, "");
        } catch (err) {
          status(out, err.message, "fault");
        } finally {
          show.disabled = false;
        }
      });
      row.querySelector("[data-secret-delete]").addEventListener("click", async (event) => {
        const forget = event.target.getAttribute("data-secret-delete") === "forget";
        if (forget && !(await window.fuseConfirm("Delete this value? Chats that hold its stand-in will no longer get the real value.", { confirmLabel: "Delete", danger: true }))) return;
        act(out, () => api(`/settings/secrets/${id}`, "DELETE"));
      });
    });
  }

  const agent = root.querySelector("[data-agent-form]");
  if (agent) autosave(agent, async () => {
    await api("/hosts/settings", "POST", {
      agent_coding: agent.elements.agent_coding.checked,
      allow_nested_spawn: agent.elements.allow_nested_spawn.checked,
      default_chat_permissions: agent.elements.default_chat_permissions.value,
      default_project_permissions: agent.elements.default_project_permissions.value,
    });
    return "Saved.";
  });

  const web = root.querySelector("[data-web-form]");
  if (web) {
    const out = web.querySelector("[data-web-status]");
    // The page groups machines by network, so it is drawn again from the server.
    const reload = () => { window.location.hash = "web"; window.location.reload(); };
    // A proxy row shows under a picked machine; only a typed or removed proxy is sent.
    const proxies = {};
    const removed = new Set();
    web.querySelectorAll('input[name="web_machine"]').forEach((box) => {
      box.addEventListener("change", () => {
        const row = web.querySelector(`[data-web-proxy-row="${box.value}"]`);
        if (row) row.hidden = !box.checked;
      });
    });
    web.querySelectorAll('input[name="web_proxy"]').forEach((input) => {
      input.addEventListener("input", () => {
        const url = input.value.trim();
        if (url || removed.has(input.dataset.host)) proxies[input.dataset.host] = url;
        else delete proxies[input.dataset.host];
      });
    });
    web.querySelectorAll("[data-web-proxy-clear]").forEach((btn) => {
      btn.addEventListener("click", () => {
        proxies[btn.dataset.webProxyClear] = "";
        removed.add(btn.dataset.webProxyClear);
        web.requestSubmit();
      });
    });
    autosave(web, async () => {
      const machines = [...web.querySelectorAll('input[name="web_machine"]:checked')].map((el) => Number(el.value));
      const picked = Object.fromEntries(Object.entries(proxies).filter(([id]) => machines.includes(Number(id))));
      await api("/settings/web", "POST", { machines, proxies: picked });
      for (const [id, val] of Object.entries(picked)) {
        if (proxies[id] === val) delete proxies[id];
        removed.delete(id);
        const input = web.querySelector(`input[name="web_proxy"][data-host="${id}"]`);
        if (input) {
          input.placeholder = val || "Optional proxy: socks5://user:pass@host:port";
          if (input.value.trim() === val) input.value = "";
        }
        const clearBtn = web.querySelector(`[data-web-proxy-clear="${id}"]`);
        if (clearBtn) clearBtn.hidden = !val;
      }
      api("/settings/web/detect", "POST", {}).catch(() => {});
      return "Saved.";
    });
    const detect = web.querySelector("[data-web-detect]");
    detect?.addEventListener("click", async () => {
      detect.disabled = true;
      status(out, "Reading public IPs…");
      try {
        await api("/settings/web/detect", "POST", {});
        reload();
      } catch (err) {
        status(out, err.message, "fault");
        detect.disabled = false;
      }
    });
  }

  const backup = root.querySelector("[data-backup-file]");
  if (backup) {
    const choose = root.querySelector("[data-backup-choose]");
    const out = root.querySelector("[data-backup-status]");
    choose.addEventListener("click", () => backup.click());
    backup.addEventListener("change", async () => {
      const file = backup.files[0];
      backup.value = "";
      if (!file) return;
      status(out, "");
      if (file.size > 1024 ** 3) return status(out, "Choose a ZIP up to 1 GiB.", "fault");
      if (!(await window.fuseConfirm(`Restore chats from ${file.name}? Changed chats are restored as separate copies. Chats whose projects no longer exist become personal chats.`, { confirmLabel: "Restore chats" }))) return;
      choose.disabled = true;
      status(out, "Restoring chats…");
      try {
        const res = await fetch("/settings/chat-backup", {
          method: "POST", body: file,
          headers: { "Content-Type": "application/zip", Accept: "application/json", "X-CSRF-Token": csrf() },
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok || data.skipped == null) {
          throw new Error(data.detail || (res.status === 413 ? "The server rejected the file size." : "Could not restore chats. Try again."));
        }
        const total = data.personal + data.project + data.detached;
        const missing = data.detached ? ` ${data.detached} restored as personal chats because the project was missing.` : "";
        const damaged = data.unreadable ? ` Unreadable at export: ${data.unreadable}. See unreadable/ in the ZIP.` : "";
        status(out, `Restored: ${total}. Already saved: ${data.skipped}.${missing}${damaged}`, data.unreadable ? "fault" : "ok");
      } catch (err) {
        status(out, err.message, "fault");
      } finally {
        choose.disabled = false;
      }
    });
  }

  const cleanup = root.querySelector("[data-cleanup-form]");
  if (cleanup) {
    const f = cleanup.elements;
    const sync = () => {
      cleanup.querySelectorAll("[data-cleanup-group]").forEach((el) => {
        const on = f[el.getAttribute("data-cleanup-group") + "_on"].checked;
        el.classList.toggle("is-off", !on);
        el.querySelectorAll("input, select").forEach((input) => { input.disabled = !on; });
      });
    };
    cleanup.querySelectorAll("[data-cleanup-toggle]").forEach((el) => el.addEventListener("change", sync));
    sync();
    const interval = (input) => {
      const value = input.valueAsNumber;
      if (!Number.isInteger(value) || value < 1) throw new Error("Enter a whole number of at least 1.");
      return value;
    };
    autosave(cleanup, async () => {
      const hours = f.archive_on.checked ? interval(f.archive_value) * (f.archive_unit.value === "days" ? 24 : 1) : 0;
      const days = f.delete_on.checked ? interval(f.delete_days) : 0;
      if (hours > 8760) throw new Error("Auto-archive can wait at most a year.");
      if (days > 3650) throw new Error("Auto-delete can wait at most ten years.");
      await api("/settings/cleanup", "POST", {
        archive_hours: hours,
        archive_chats: f.archive_chats.checked,
        archive_projects: f.archive_projects.checked,
        delete_days: days,
      });
      return hours || days ? "Saved. Cleanup runs every few minutes." : "Saved. Nothing is archived or deleted automatically.";
    });
  }

  // Appearance tab: the same controls as chat's Appearance sheet, bound by
  // chat-appearance.js. Show thinking is chat's own preference (chat/state.js
  // reads the same key), so it is mirrored here.
  const thinking = root.querySelector("[data-thinking-toggle]");
  if (thinking) {
    const STORE_THINKING = "fuse.chat.thinking.v1";
    try { thinking.checked = localStorage.getItem(STORE_THINKING) === "shown"; } catch (_) {}
    thinking.addEventListener("change", () => {
      try { localStorage.setItem(STORE_THINKING, thinking.checked ? "shown" : "hidden"); } catch (_) {}
    });
  }
  const effortWarn = root.querySelector("[data-effort-cache-warn-toggle]");
  if (effortWarn) {
    const STORE_EFFORT_CACHE_WARN = "fuse.chat.effortCacheWarn";
    try { effortWarn.checked = localStorage.getItem(STORE_EFFORT_CACHE_WARN) !== "off"; } catch (_) {}
    effortWarn.addEventListener("change", () => {
      try { localStorage.setItem(STORE_EFFORT_CACHE_WARN, effortWarn.checked ? "on" : "off"); } catch (_) {}
    });
  }

  const bell = root.querySelector("[data-notif-toggle]");
  const state = root.querySelector("[data-notif-state]");
  if (bell && state) {
    const paint = () => {
      if (bell.hidden) {
        state.textContent = "Not available on this server";
        return;
      }
      state.textContent = bell.getAttribute("aria-pressed") === "true" ? "On" : "Off";
    };
    new MutationObserver(paint).observe(bell, { attributes: true, attributeFilter: ["aria-pressed", "hidden"] });
    if (!("serviceWorker" in navigator) || !("Notification" in window)) {
      bell.hidden = true;
      state.textContent = "Not supported in this browser";
    } else {
      paint();
    }
  }
})();
