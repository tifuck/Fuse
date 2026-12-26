(() => {
  const root = document.querySelector("[data-sched]");
  if (!root) return;
  const cfg = JSON.parse(document.getElementById("sched-config")?.textContent || "{}");
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const list = root.querySelector("[data-sched-list]");
  const empty = root.querySelector("[data-sched-empty]");
  const upcoming = root.querySelector("[data-sched-upcoming]");
  const summary = root.querySelector("[data-sched-summary]");
  const err = root.querySelector("[data-page-error]");
  const modal = root.querySelector("[data-sched-modal]");
  const form = root.querySelector("[data-sched-form]");
  const formErr = root.querySelector("[data-sched-error]");
  const detail = root.querySelector("[data-sched-detail]");
  const detailTitle = root.querySelector("[data-detail-title]");
  const detailBody = root.querySelector("[data-detail-body]");
  const preview = root.querySelector("[data-f-preview]");
  const $f = (sel) => form.querySelector(sel);
  let items = cfg.schedules || [];
  let editing = null;
  let openId = null;
  let openData = null;
  let listGen = 0;
  let detailGen = 0;
  let detailController = null;
  let polling = false;
  let idleTicks = 0;
  let detailAt = 0;
  let today = window.fuseTime.dayNumber(Date.now());
  let modalBusy = false;
  const busyIds = new Set();
  // Results of Check now, shown on the row for a minute: id -> {hit, at}.
  const checks = {};

  async function api(path, opts = {}) {
    const headers = { "X-CSRF-Token": csrf, ...(opts.headers || {}) };
    if (opts.body && !(opts.body instanceof FormData) && typeof opts.body !== "string") {
      headers["Content-Type"] = "application/json";
      opts = { ...opts, body: JSON.stringify(opts.body) };
    }
    const res = await fetch(path, { credentials: "same-origin", ...opts, headers });
    const data = await res.json().catch(() => null);
    if (!res.ok) {
      const msg = data?.error?.message || res.statusText || "Request failed";
      const error = new Error(msg);
      error.status = res.status;
      error.rejected = data?.error?.type === "schedule" && [400, 404, 413, 422].includes(res.status);
      throw error;
    }
    if (!data || typeof data !== "object" || Array.isArray(data)) throw new Error("Invalid server response. Try again.");
    return data;
  }

  function showError(node, error) {
    if (!node) return;
    node.hidden = !error;
    node.textContent = error ? String(error.message || error) : "";
  }

  function escapeHtml(value) {
    return escapeText(value);
  }
  function escapeAttr(value) {
    return escapeHtml(value).replace(/`/g, "&#96;");
  }

  // Stored times are UTC, with or without the trailing Z.
  function toDate(iso) {
    if (!iso) return null;
    const s = String(iso);
    const d = new Date(/(Z|[+-]\d\d:?\d\d)$/.test(s) ? s : s + "Z");
    return Number.isFinite(d.getTime()) ? d : null;
  }

  function fmtWhen(iso) {
    if (!iso) return "—";
    const d = toDate(iso);
    if (!d) return iso;
    return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  }

  function fmtTime(d) {
    return d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  }

  // "today 09:00", "Tue 09:00" within the week, else "Dec 21, 09:00".
  function fmtNext(iso) {
    const d = toDate(iso);
    if (!d) return "—";
    const days = window.fuseTime.dayNumber(d) - window.fuseTime.dayNumber(Date.now());
    if (days === 0) return `today ${fmtTime(d)}`;
    if (days === 1) return `tomorrow ${fmtTime(d)}`;
    if (days > 1 && days < 7) return `${d.toLocaleDateString(undefined, { weekday: "short" })} ${fmtTime(d)}`;
    return fmtWhen(iso);
  }

  function fmtAgo(iso) {
    const d = toDate(iso);
    if (!d) return "never";
    const s = Math.round((Date.now() - d.getTime()) / 1000);
    if (s < 45) return "just now";
    if (s < 3600) return `${Math.round(s / 60)} min ago`;
    if (s < 86400) return `${Math.round(s / 3600)} h ago`;
    return fmtWhen(iso);
  }

  function ago(iso) {
    return `<span data-ago="${escapeAttr(iso || "")}"></span>`;
  }

  function updateClocks(scope = root) {
    scope.querySelectorAll("[data-ago]").forEach((node) => {
      const text = fmtAgo(node.dataset.ago);
      if (node.textContent !== text) node.textContent = text;
    });
    scope.querySelectorAll(".sched-check").forEach((node) => {
      if (Date.now() >= Number(node.dataset.until)) node.remove();
    });
  }

  function fmtSeconds(sec) {
    const n = Number(sec) || 0;
    if (n >= 86400 && n % 86400 === 0) return `${n / 86400} day${n === 86400 ? "" : "s"}`;
    if (n >= 3600 && n % 3600 === 0) return `${n / 3600} h`;
    if (n >= 60 && n % 60 === 0) return `${n / 60} min`;
    return `${n} s`;
  }

  // The stored UTC moment as wall time in a zone, for a datetime-local input
  // (sv-SE reads "YYYY-MM-DD HH:MM").
  function wallTime(iso, zone) {
    const d = toDate(iso);
    if (!d) return "";
    return d.toLocaleString("sv-SE", {
      timeZone: zone || "UTC", year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit",
    }).replace(" ", "T");
  }

  // Seconds as a number and the largest unit (from units) that divides it.
  function splitSeconds(sec, units) {
    const n = Number(sec) || 0;
    const unit = units.find((u) => n >= u && n % u === 0) || units[units.length - 1];
    return { n: Math.max(1, Math.round(n / unit)), unit };
  }

  function statusLabel(status) {
    const map = {
      running: "Running",
      completed: "Done",
      failed: "Failed",
      vault_locked: "Vault locked",
      skipped_overlap: "Skipped",
      skipped_capacity: "Busy",
      skipped_catchup: "Missed",
      queued: "Queued",
      cancelled: "Cancelled",
      interrupted: "Interrupted",
    };
    return map[status] || status || "—";
  }

  const CONDITIONS = {
    match: "output matches",
    no_match: "output does not match",
    changed: "output changes",
    exit_zero: "command succeeds",
    exit_nonzero: "command fails",
  };

  function isWatch(item) {
    return item.recur_kind === "watch";
  }

  function isActive(item) {
    return Boolean(item.enabled) && !item.paused;
  }

  function isFailing(item) {
    return item.last_status === "failed" || item.last_status === "vault_locked" || Number(item.watch?.fail_streak || 0) >= 5;
  }

  function targetLabel(item) {
    if (item.target === "project") {
      const name = item.project_name || "Project";
      return item.host_alias ? `${name} / ${item.host_alias}` : name;
    }
    return item.fresh_each_fire ? "New chat each run" : "One chat";
  }

  function chatHref(threadId) {
    return threadId ? `/chat?t=${encodeURIComponent(threadId)}` : "";
  }

  function hostLabel(item) {
    const w = item.watch || {};
    if (w.host_alias) return w.host_alias;
    return w.host_id ? "a machine" : "a removed machine";
  }

  function restLabel(item) {
    if (!item.enabled) return "Ended";
    return item.paused ? "Paused" : "";
  }

  // The live line under a task: when it runs next, or what its watch saw.
  function stateHtml(item) {
    const rest = restLabel(item);
    const parts = rest ? [`<span class="sched-muted">${rest}</span>`] : [];
    if (!rest && item.next_fire_at) parts.push(`<span>Next <b>${escapeHtml(fmtNext(item.next_fire_at))}</b></span>`);
    const w = item.watch;
    if (isWatch(item) && w) {
      if (!w.host_id) parts.push(`<span class="sched-warn">Machine removed</span>`);
      else if (w.host_online === false) parts.push(`<span class="sched-warn">Machine offline, checks resume when it reconnects</span>`);
      parts.push(`<span>${w.last_check_at ? `Checked ${ago(w.last_check_at)}` : "Not checked yet"}</span>`);
      if (w.last_exit !== null && w.last_exit !== undefined && w.last_exit !== "") parts.push(`<span>Exit ${escapeHtml(String(w.last_exit))}</span>`);
      const check = checks[item.id];
      if (check && Date.now() - check.at < 60000) {
        parts.push(`<span class="sched-check ${check.hit ? "is-hit" : ""}" data-until="${check.at + 60000}">${check.hit ? "Condition holds" : "Condition does not hold"}</span>`);
      }
    }
    if (item.last_fire_at) parts.push(`<span>Last run ${ago(item.last_fire_at)}${item.last_status === "completed" ? ", done" : ""}</span>`);
    if (w?.last_error) parts.push(`<span class="sched-err" title="${escapeAttr(w.last_error)}">${escapeHtml(w.last_error)}</span>`);
    return parts.join("");
  }

  function limitsText(item) {
    const out = [];
    if (item.max_fires && item.recur_kind !== "once") out.push(`${Number(item.fire_count || 0)} of ${item.max_fires} runs`);
    if (item.ends_at) out.push(`until ${fmtWhen(item.ends_at)}`);
    return out;
  }

  function rowHtml(item) {
    const watch = isWatch(item);
    const fault = isFailing(item);
    // A finished run is said in the state line; the badge marks the rest.
    const status = item.last_status && item.last_status !== "completed"
      ? `<span class="sched-status is-${escapeAttr(item.last_status)}" title="${escapeAttr(item.last_error || `Last run ${fmtWhen(item.last_fire_at)}`)}">${escapeHtml(statusLabel(item.last_status))}</span>`
      : "";
    const meta = [item.when || "", targetLabel(item), ...limitsText(item)].filter(Boolean);
    const href = chatHref(item.thread_id);
    // A watch's own error already shows in its state line.
    const watchErr = watch ? item.watch?.last_error || "" : "";
    const error = item.last_error && !(watchErr && item.last_error.includes(watchErr))
      ? `<p class="sched-row-err" title="${escapeAttr(item.last_error)}">${escapeHtml(item.last_error)}</p>` : "";
    const pauseTitle = !item.enabled ? "Ended" : (item.paused ? "Paused: turn on to resume" : "On: turn off to pause");
    const isBusy = busyIds.has(item.id);
    const dis = isBusy ? " disabled" : "";
    return `<article class="sched-row${fault ? " is-fault" : ""}${openId === item.id ? " is-open" : ""}${isActive(item) ? "" : " is-off"}" data-id="${escapeAttr(item.id)}">
      <label class="skills-toggle sched-toggle" title="${escapeAttr(pauseTitle)}">
        <input type="checkbox" role="switch" data-pause aria-label="${escapeAttr(`${item.name}: on`)}"${isActive(item) ? " checked" : ""}${item.enabled && !isBusy ? "" : " disabled"}>
        <span class="skills-switch" aria-hidden="true"></span>
      </label>
      <div class="sched-row-main">
        <div class="sched-row-head">
          <button type="button" class="sched-name" data-act="open" aria-expanded="${openId === item.id}" title="${escapeAttr(item.name)}">${escapeHtml(item.name)}</button>
          ${status}
        </div>
        <p class="sched-row-meta facts">${meta.map((m) => `<span>${escapeHtml(m)}</span>`).join("")}</p>
        <p class="sched-row-state facts">${stateHtml(item)}</p>
        ${error}
      </div>
      <div class="sched-row-actions">
        <button type="button" class="btn sm ghost" data-act="run"${dis}>Run now</button>
        ${watch ? `<button type="button" class="btn sm ghost" data-act="check"${dis}>Check now</button>` : ""}
        ${href ? `<a class="btn sm ghost" href="${href}">Open chat</a>` : ""}
        <button type="button" class="btn sm ghost" data-act="edit"${dis}>Edit</button>
        <button type="button" class="btn sm ghost sched-del" data-act="delete" aria-label="${escapeAttr(`Delete ${item.name}`)}"${dis}>Delete</button>
      </div>
    </article>`;
  }

  function renderSummary() {
    if (!summary) return;
    root.classList.toggle("is-empty", !items.length);
    const counts = {
      active: items.filter(isActive).length,
      watching: items.filter((s) => isWatch(s) && isActive(s)).length,
      failing: items.filter(isFailing).length,
    };
    for (const [key, value] of Object.entries(counts)) {
      const node = summary.querySelector(`[data-count="${key}"]`);
      if (node && node.textContent !== String(value)) node.textContent = String(value);
    }
    summary.querySelector('[data-count-wrap="failing"]')?.classList.toggle("is-bad", counts.failing > 0);
  }

  const drawn = new WeakMap();
  function setHtml(node, html) {
    if (drawn.get(node) === html) return;
    const active = document.activeElement;
    let selector;
    if (node.contains(active)) {
      const row = active.closest("[data-id]");
      const prefix = row ? `[data-id="${CSS.escape(row.dataset.id)}"] ` : "";
      if (active.dataset.upcoming) selector = `[data-upcoming="${CSS.escape(active.dataset.upcoming)}"]`;
      else if (active.dataset.fire) selector = `[data-fire="${CSS.escape(active.dataset.fire)}"]`;
      else if (active.href) selector = prefix + "a";
      else if (row) selector = prefix + (active.dataset.act ? `[data-act="${CSS.escape(active.dataset.act)}"]` : "[data-pause]");
    }
    node.innerHTML = html;
    drawn.set(node, html);
    updateClocks(node);
    if (selector) node.querySelector(selector)?.focus({ preventScroll: true });
  }

  function renderUpcoming() {
    if (!upcoming) return;
    const now = Date.now();
    const horizon = now + 7 * 86400000;
    const due = items
      .filter((s) => !isWatch(s) && isActive(s) && s.next_fire_at)
      .map((s) => ({ item: s, at: toDate(s.next_fire_at) }))
      .filter((e) => e.at && e.at.getTime() <= horizon)
      .sort((a, b) => a.at - b.at);
    if (!due.length) {
      setHtml(upcoming, `<p class="sched-none">No runs scheduled.</p>`);
      return;
    }
    const today = window.fuseTime.dayNumber(now);
    const groups = new Map();
    for (const entry of due) {
      const day = window.fuseTime.dayNumber(entry.at);
      if (!groups.has(day)) groups.set(day, []);
      groups.get(day).push(entry);
    }
    setHtml(upcoming, [...groups.entries()].map(([day, entries]) => {
      const first = entries[0].at;
      const label = day <= today ? "Today" : day === today + 1 ? "Tomorrow"
        : first.toLocaleDateString(undefined, { weekday: "long", month: "short", day: "numeric" });
      return `<section class="sched-day">
        <h3>${escapeHtml(label)}</h3>
        <ul>${entries.map(({ item, at }) => `<li>
          <time datetime="${escapeAttr(at.toISOString())}">${escapeHtml(fmtTime(at))}</time>
          <button type="button" class="sched-day-name" data-upcoming="${escapeAttr(item.id)}">${escapeHtml(item.name)}</button>
        </li>`).join("")}</ul>
      </section>`;
    }).join(""));
  }

  function render() {
    renderSummary();
    renderUpcoming();
    if (!list) return;
    if (empty) empty.hidden = items.length > 0;
    list.hidden = !items.length;
    setHtml(list, items.map(rowHtml).join(""));
  }

  function factRow(label, value, { mono = false } = {}) {
    if (value === "" || value === null || value === undefined) return "";
    return `<div><dt>${escapeHtml(label)}</dt><dd${mono ? ' class="mono"' : ""}>${escapeHtml(value)}</dd></div>`;
  }

  function watchHtml(item) {
    const w = item.watch;
    if (!w) return `<p class="sched-none">Watch details are not available yet.</p>`;
    const rule = CONDITIONS[w.condition] || w.condition || "";
    const exit = w.last_exit === null || w.last_exit === undefined || w.last_exit === "" ? "" : String(w.last_exit);
    const host = `${hostLabel(item)}${w.host_id && w.host_online === false ? " (offline)" : ""}`;
    return `<section class="sched-sub">
      <h3>Watch</h3>
      <dl class="sched-facts">
        ${factRow("Machine", host)}
        ${factRow("Folder", w.cwd || "~", { mono: true })}
        ${factRow("Runs when", rule)}
        ${["match", "no_match"].includes(w.condition) ? factRow("Pattern", w.pattern || "", { mono: true }) : ""}
        ${factRow("Checks every", w.every_seconds ? fmtSeconds(w.every_seconds) : "")}
        ${factRow("Waits after a run", w.cooldown_seconds ? fmtSeconds(w.cooldown_seconds) : "")}
        <div><dt>Last check</dt><dd>${ago(w.last_check_at)}</dd></div>
        ${factRow("Next check", w.next_check_at && isActive(item) ? fmtNext(w.next_check_at) : "")}
        ${factRow("Last exit", exit, { mono: true })}
        ${factRow("Last fired", w.last_fired_at ? fmtWhen(w.last_fired_at) : "")}
        ${w.fail_streak ? factRow("Failed checks in a row", String(w.fail_streak)) : ""}
      </dl>
      <p class="sched-label">Command</p>
      <pre class="sched-pre">${escapeHtml(w.command || "")}</pre>
      ${w.last_output ? `<p class="sched-label">Last output</p><pre class="sched-pre">${escapeHtml(w.last_output)}</pre>` : ""}
      ${w.last_error ? `<p class="sched-label">Last error</p><p class="sched-row-err is-full">${escapeHtml(w.last_error)}</p>` : ""}
    </section>`;
  }

  function firesHtml(fires) {
    if (!fires) return `<p class="sched-none">Loading…</p>`;
    if (!fires.length) return `<p class="sched-none">No runs yet.</p>`;
    return `<ol class="sched-fires">${fires.map((row) => {
      const href = chatHref(row.thread_id);
      const fault = row.status === "failed" || row.status === "vault_locked";
      const trigger = row.trigger === "manual" ? "Manual" : "";
      return `<li class="${fault ? "is-fault" : ""}">
        <span class="sched-when">${escapeHtml(fmtWhen(row.started_at))}</span>
        <span class="sched-fire-what"><span class="sched-status is-${escapeAttr(row.status)}">${escapeHtml(statusLabel(row.status))}</span>${trigger ? `<span class="sched-muted">${trigger}</span>` : ""}</span>
        ${href ? `<a class="sched-open" href="${href}" data-fire="${escapeAttr(row.id)}">Open chat</a>` : `<span class="sched-muted">—</span>`}
        ${row.error ? `<span class="sched-err" title="${escapeAttr(row.error)}">${escapeHtml(row.error)}</span>` : ""}
      </li>`;
    }).join("")}</ol>`;
  }

  function renderDetail(item, data) {
    if (!detail) return;
    detail.hidden = false;
    if (detailTitle.textContent !== item.name) detailTitle.textContent = item.name;
    const watch = isWatch(item);
    const when = item.when || "";
    const zone = item.timezone || "";
    const next = (data?.preview || []).slice(0, 5);
    setHtml(detailBody, `
      <dl class="sched-facts">
        ${watch ? "" : factRow("Starts", when)}
        ${factRow("Runs in", targetLabel(item))}
        ${factRow("Model", item.model || "")}
        ${when.includes(`(${zone})`) ? "" : factRow("Timezone", zone)}
        ${factRow("Limits", limitsText(item).join(", "))}
        ${factRow("State", restLabel(item))}
      </dl>
      ${watch ? watchHtml(item) : ""}
      ${!watch && isActive(item) ? `<section class="sched-sub">
        <h3>Next runs</h3>
        ${data ? (next.length ? `<ul class="sched-next facts">${next.map((t) => `<li>${escapeHtml(fmtNext(t))}</li>`).join("")}</ul>` : `<p class="sched-none">No more runs.</p>`) : `<p class="sched-none">Loading…</p>`}
      </section>` : ""}
      <section class="sched-sub">
        <h3>History</h3>
        ${data ? firesHtml(data.fires || []) : firesHtml(null)}
      </section>`);
  }

  async function refreshDetail(item, first = false) {
    if (detailController) detailController.abort();
    const own = (detailController = new AbortController());
    const gen = ++detailGen;
    const targetId = item.id;
    try {
      const data = await api("/schedules/" + encodeURIComponent(targetId), { signal: own.signal });
      if (gen !== detailGen || openId !== targetId) return;
      const fresh = items.find((s) => s.id === targetId);
      // The list owns task fields. Detail adds only the preview and run history.
      openData = data;
      detailAt = Date.now();
      renderDetail(fresh || item, data);
    } catch (error) {
      if (error?.name === "AbortError" || gen !== detailGen || openId !== targetId) return;
      // A background refresh keeps what is shown and retries on the next
      // poll; a first load must not sit at "Loading…".
      if (first && openId === targetId && detailBody) {
        setHtml(detailBody, `<p class="sched-none">Could not load this task. Trying again shortly.</p>`);
      }
    } finally {
      if (detailController === own) detailController = null;
    }
  }

  function closeDetail() {
    detailGen += 1;
    if (detailController) {
      detailController.abort();
      detailController = null;
    }
    openId = null;
    openData = null;
    if (detail) detail.hidden = true;
    render();
  }

  async function toggleDetail(item) {
    if (openId === item.id) {
      closeDetail();
      return;
    }
    openId = item.id;
    openData = null;
    render();
    renderDetail(item, null);
    detail?.scrollIntoView({ block: "nearest", behavior: "smooth" });
    await refreshDetail(item, true);
  }

  function replaceItem(saved) {
    const idx = items.findIndex((s) => s.id === saved.id);
    if (idx >= 0) items[idx] = { ...items[idx], ...saved };
    else items.unshift(saved);
  }

  // —— Form ——

  function setSeg(group, value) {
    group.querySelectorAll("button[value]").forEach((btn) => {
      const on = btn.value === value;
      btn.classList.toggle("on", on);
      btn.setAttribute("aria-checked", String(on));
      btn.tabIndex = on ? 0 : -1;
    });
  }
  function getSeg(group) {
    return group.querySelector("button.on")?.value || group.querySelector("button[value]")?.value || "";
  }
  const triggerSeg = $f("[data-f-trigger]");
  const endSeg = $f("[data-f-end]");

  function fillSelects() {
    const models = $f("[data-f-model]");
    const projects = $f("[data-f-project]");
    const hostSel = $f("[data-f-host]");
    if (models) {
      models.innerHTML = (cfg.models || []).map((m) => `<option value="${escapeAttr(m.id)}">${escapeHtml(m.name)}</option>`).join("");
    }
    if (projects) {
      projects.innerHTML = (cfg.projects || []).map((p) => `<option value="${escapeAttr(p.id)}">${escapeHtml(p.name)} / ${escapeHtml(p.host_alias)}</option>`).join("");
    }
    if (hostSel) {
      hostSel.innerHTML = (cfg.hosts || []).map((h) => `<option value="${escapeAttr(h.id)}">${escapeHtml(h.alias)}${h.online === false ? " (offline)" : ""}</option>`).join("");
    }
  }

  function selectTarget(select, id, label) {
    select.value = id ? String(id) : "";
    if (!select.value && select.options.length) {
      const missing = new Option(`Unavailable, choose a ${label}`, "", false, true);
      missing.disabled = true;
      select.prepend(missing);
      select.value = "";
    }
  }

  function builderState() {
    const trigger = getSeg(triggerSeg);
    const kind = $f("[data-f-builder]").value;
    $f("[data-f-once-box]").hidden = trigger !== "once";
    $f("[data-f-repeat-box]").hidden = trigger !== "repeat";
    $f("[data-f-watch-box]").hidden = trigger !== "watch";
    $f("[data-f-time-wrap]").hidden = !["daily", "weekly"].includes(kind);
    $f("[data-f-every-wrap]").hidden = kind !== "every";
    $f("[data-f-cron-wrap]").hidden = kind !== "cron";
    $f("[data-f-dows]").hidden = kind !== "weekly";
    const noHosts = !(cfg.hosts || []).length && !$f("[data-f-host]").options.length;
    $f("[data-f-no-hosts]").hidden = !noHosts;
    $f("[data-f-host-wrap]").hidden = noHosts;
    $f("[data-f-pattern-wrap]").hidden = !["match", "no_match"].includes($f("[data-f-condition]").value);
    $f("[data-f-event-vars]").hidden = trigger !== "watch";
    $f("[data-f-end-box]").hidden = trigger === "once";
    const end = getSeg(endSeg);
    $f("[data-f-ends-wrap]").hidden = end !== "date" && end !== "both";
    $f("[data-f-max-wrap]").hidden = end !== "count" && end !== "both";
    const target = $f("[data-f-target]").value;
    $f("[data-f-project-wrap]").hidden = target !== "project";
    $f("[data-f-coding-wrap]").hidden = target === "project";
    const codingOn = target === "project" || $f("[data-f-coding]").checked;
    const note = $f("[data-f-coding-note]");
    if (note) note.hidden = !codingOn;
  }

  function weekdays() {
    let mask = 0;
    form.querySelectorAll("[data-f-dows] input:checked").forEach((el) => {
      mask |= 1 << Number(el.value);
    });
    return mask;
  }

  function amount(nSel, unitSel) {
    return Math.max(1, Math.round(Number($f(nSel).value) || 1)) * Number($f(unitSel).value);
  }

  function instant(input, original, zone) {
    const value = $f(input).value.trim();
    // A datetime-local field loses seconds and the offset of a repeated hour.
    if (original && editing.timezone === zone && wallTime(original, zone) === value) return original;
    return value || null;
  }

  function payload() {
    const trigger = getSeg(triggerSeg);
    const builder = $f("[data-f-builder]").value;
    const target = $f("[data-f-target]").value;
    const data = {
      name: $f("[data-f-name]").value.trim(),
      model: $f("[data-f-model]").value,
      target,
      prompt: $f("[data-f-prompt]").value,
      timezone: $f("[data-f-tz]").value.trim() || window.fuseTime.zone(),
      allow_coding: $f("[data-f-coding]").checked,
      fresh_each_fire: $f("[data-f-fresh]").checked,
    };
    if (!editing) data.tools = ["web_search"];
    else if (!editing.enabled && $f("[data-f-reactivate]").checked) {
      data.enabled = true;
      data.paused = false;
    }
    if (target === "project") {
      const projectId = $f("[data-f-project]").value;
      if (!projectId) throw new Error("Choose a project for this task.");
      data.project_id = Number(projectId);
    }
    if (trigger === "once") {
      data.recur_kind = "once";
      data.once_at = instant("[data-f-once]", editing?.once_at, data.timezone);
      if (!data.once_at) throw new Error("Choose when this task runs.");
    } else if (trigger === "watch") {
      const condition = $f("[data-f-condition]").value;
      const hostId = $f("[data-f-host]").value;
      if (!hostId) throw new Error("Choose a machine for this watch.");
      data.recur_kind = "watch";
      data.watch = {
        host_id: Number(hostId),
        command: $f("[data-f-command]").value,
        cwd: $f("[data-f-cwd]").value.trim() || "~",
        every_seconds: amount("[data-f-check-n]", "[data-f-check-unit]"),
        condition,
        pattern: ["match", "no_match"].includes(condition) ? $f("[data-f-pattern]").value : "",
        cooldown_seconds: amount("[data-f-cool-n]", "[data-f-cool-unit]"),
      };
    } else if (builder === "daily") {
      data.recur_kind = "cron";
      data.builder = "daily";
      data.at_local = $f("[data-f-time]").value || "09:00";
    } else if (builder === "weekly") {
      data.recur_kind = "cron";
      data.builder = "weekly";
      data.at_local = $f("[data-f-time]").value || "09:00";
      data.weekdays = weekdays();
    } else if (builder === "every") {
      data.recur_kind = "every";
      data.every_seconds = amount("[data-f-every-n]", "[data-f-every-unit]");
    } else {
      data.recur_kind = "cron";
      data.cron_expr = $f("[data-f-cron]").value.trim();
    }
    if (trigger === "once") return data;
    const end = getSeg(endSeg);
    data.ends_at = end === "date" || end === "both" ? instant("[data-f-ends]", editing?.ends_at, data.timezone) : null;
    data.max_fires = end === "count" || end === "both" ? Math.max(1, Math.round(Number($f("[data-f-max]").value) || 1)) : null;
    return data;
  }

  let previewSeq = 0;
  async function refreshPreview() {
    if (!preview) return;
    // Latest edit wins: an older response must not overwrite a newer one.
    const seq = ++previewSeq;
    if (getSeg(triggerSeg) === "watch") {
      preview.textContent = "";
      return;
    }
    const name = $f("[data-f-name]").value.trim();
    const prompt = $f("[data-f-prompt]").value.trim();
    if (!name || !prompt) {
      preview.textContent = "";
      return;
    }
    try {
      const data = await api("/schedules/preview", { method: "POST", body: { ...payload(), id: editing?.id } });
      if (seq !== previewSeq) return;
      const next = (data.preview || []).slice(0, 5).map((t) => `<span>${escapeHtml(fmtWhen(t))}</span>`).join("");
      preview.innerHTML = next ? `<span>Next runs</span>${next}` : escapeHtml(data.when || "");
    } catch (error) {
      if (seq !== previewSeq) return;
      preview.textContent = error.message || "";
    }
  }

  function setAmount(nSel, unitSel, sec, units) {
    const { n, unit } = splitSeconds(sec, units);
    $f(nSel).value = String(n);
    $f(unitSel).value = String(unit);
  }

  function openModal(item) {
    editing = item || null;
    form.reset();
    showError(formErr, "");
    fillSelects();
    setSeg(triggerSeg, "repeat");
    // Drafts and the API can set both stop conditions at once.
    endSeg.querySelector('button[value="both"]')?.remove();
    if (item?.max_fires && item.ends_at) {
      const both = endSeg.querySelector('button[value="count"]').cloneNode(false);
      both.value = "both";
      both.textContent = "Both";
      both.title = "Stop at the date or the run count, whichever comes first";
      endSeg.append(both);
    }
    setSeg(endSeg, "never");
    $f("[data-f-reactivate-wrap]").hidden = !item || item.enabled;
    root.querySelector("[data-sched-run]").hidden = !item;
    root.querySelector("[data-sched-delete]").hidden = !item;
    document.getElementById("sched-title").textContent = item ? "Edit task" : "New task";
    const zone = (item && item.timezone) || window.fuseTime.zone();
    $f("[data-f-tz]").value = zone;
    if (item) {
      $f("[data-f-name]").value = item.name || "";
      $f("[data-f-model]").value = item.model || "";
      $f("[data-f-target]").value = item.target || "chat";
      if (item.target === "project") selectTarget($f("[data-f-project]"), item.project_id, "project");
      $f("[data-f-prompt]").value = item.prompt || "";
      $f("[data-f-coding]").checked = Boolean(item.allow_coding);
      $f("[data-f-fresh]").checked = Boolean(item.fresh_each_fire);
      if (isWatch(item)) {
        setSeg(triggerSeg, "watch");
        const w = item.watch || {};
        selectTarget($f("[data-f-host]"), w.host_id, "machine");
        $f("[data-f-command]").value = w.command || "";
        $f("[data-f-cwd]").value = w.cwd || "~";
        if (w.every_seconds) setAmount("[data-f-check-n]", "[data-f-check-unit]", w.every_seconds, [3600, 60, 1]);
        $f("[data-f-condition]").value = CONDITIONS[w.condition] ? w.condition : "match";
        $f("[data-f-pattern]").value = w.pattern || "";
        if (w.cooldown_seconds) setAmount("[data-f-cool-n]", "[data-f-cool-unit]", w.cooldown_seconds, [3600, 60, 1]);
      } else if (item.recur_kind === "once") {
        setSeg(triggerSeg, "once");
        $f("[data-f-once]").value = wallTime(item.once_at, zone);
      } else if (item.recur_kind === "every") {
        $f("[data-f-builder]").value = "every";
        setAmount("[data-f-every-n]", "[data-f-every-unit]", item.every_seconds || 3600, [86400, 3600, 60]);
      } else if (item.weekdays) {
        $f("[data-f-builder]").value = "weekly";
        $f("[data-f-time]").value = item.at_local || "09:00";
        form.querySelectorAll("[data-f-dows] input").forEach((el) => {
          el.checked = Boolean(item.weekdays & (1 << Number(el.value)));
        });
      } else if (item.at_local) {
        $f("[data-f-builder]").value = "daily";
        $f("[data-f-time]").value = item.at_local;
      } else {
        $f("[data-f-builder]").value = "cron";
        $f("[data-f-cron]").value = item.cron_expr || "";
      }
      if (item.max_fires && item.recur_kind !== "once") {
        setSeg(endSeg, "count");
        $f("[data-f-max]").value = String(item.max_fires);
      }
      if (item.ends_at) {
        setSeg(endSeg, item.max_fires ? "both" : "date");
        $f("[data-f-ends]").value = wallTime(item.ends_at, zone);
      }
    }
    builderState();
    modal.showModal();
    refreshPreview();
  }

  // —— Actions ——

  const pending = new Map();
  const invalidAck = "Task not confirmed. Try again.";

  function taskAck(data, id) {
    if (typeof data.id !== "string" || !data.id || (id && data.id !== id) ||
        typeof data.name !== "string" || typeof data.paused !== "boolean" || typeof data.enabled !== "boolean") {
      throw new Error(invalidAck);
    }
    return data;
  }

  async function postTask(body, scheduleId = null) {
    const path = scheduleId ? "/schedules/" + encodeURIComponent(scheduleId) + "/run" : "/schedules";
    const intent = JSON.stringify([cfg.user_id, path, body]);
    // Reuse an unconfirmed command after a lost response, even across reloads.
    // Store only the digest and random id, never the prompt or watch command.
    let key, commandId;
    try {
      const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(intent));
      key = "fuse.schedule." + new Uint8Array(hash).join(".");
      commandId = sessionStorage.getItem(key);
    } catch (_) { /* In-memory retries still work without storage or HTTPS. */ }
    commandId ||= pending.get(key || intent) || crypto.getRandomValues(new Uint32Array(4)).join("-");
    pending.set(key || intent, commandId);
    try { if (key) sessionStorage.setItem(key, commandId); } catch (_) {}
    function clear() {
      pending.delete(key || intent);
      try { if (key) sessionStorage.removeItem(key); } catch (_) {}
    }
    let saved;
    try {
      saved = taskAck(await api(path, { method: "POST", body: { ...body, command_id: commandId } }), scheduleId);
    } catch (error) {
      if (error.rejected) clear();
      throw error;
    }
    if (saved.command_id !== commandId) throw new Error(invalidAck);
    if (scheduleId) {
      const fire = saved.fire;
      if (fire?.trigger !== "manual" || typeof fire.id !== "string" || !fire.id ||
          typeof fire.run_id !== "string" || typeof fire.thread_id !== "string" || typeof fire.error !== "string" ||
          !["queued", "running", "completed", "failed", "vault_locked", "skipped_capacity", "skipped_overlap",
            "cancelled", "interrupted"].includes(fire.status)) throw new Error(invalidAck);
      if (fire.status === "queued") throw new Error("Run is starting. Try again to check its status.");
      if (["running", "completed"].includes(fire.status) && !fire.run_id) throw new Error(invalidAck);
    }
    clear();
    return saved;
  }

  async function runNow(item, errNode) {
    const saved = await postTask({}, item.id);
    listGen += 1;
    replaceItem(saved);
    render();
    showError(errNode, "");
    const { fire } = saved;
    if (!["running", "completed"].includes(fire.status)) {
      throw new Error(`Run now: ${fire.error || statusLabel(fire.status)}`);
    }
    if (!fire.thread_id) throw new Error("The chat for this run is no longer available.");
    window.location.href = chatHref(fire.thread_id);
  }

  async function checkNow(item) {
    const data = await api("/schedules/" + encodeURIComponent(item.id) + "/check", { method: "POST", body: {} });
    if (!data.watch || typeof data.hit !== "boolean" || typeof data.error !== "string") throw new Error(invalidAck);
    listGen += 1;
    const fresh = items.find((s) => s.id === item.id);
    if (fresh && data.watch) fresh.watch = { ...(fresh.watch || {}), ...data.watch };
    if (data.error) delete checks[item.id];
    else checks[item.id] = { hit: Boolean(data.hit), at: Date.now() };
    render();
    if (openId === item.id && fresh) renderDetail(fresh, openData);
  }

  async function removeTask(item) {
    if (!(await window.fuseConfirm(`Delete "${item.name}"? Existing chats stay.`, { confirmLabel: "Delete", danger: true }))) return false;
    const data = await api("/schedules/" + encodeURIComponent(item.id), { method: "DELETE" });
    if (data.ok !== true) throw new Error(invalidAck);
    listGen += 1;
    items = items.filter((s) => s.id !== item.id);
    if (openId === item.id) closeDetail();
    else render();
    return true;
  }

  async function setPaused(item, paused) {
    const saved = taskAck(await api("/schedules/" + encodeURIComponent(item.id), { method: "PATCH", body: { paused } }), item.id);
    listGen += 1;
    replaceItem(saved);
    render();
    const fresh = items.find((s) => s.id === item.id);
    if (openId === item.id && fresh) renderDetail(fresh, openData);
  }

  async function busy(btn, work, itemId = null) {
    if (itemId && busyIds.has(itemId)) return;
    if (itemId) {
      busyIds.add(itemId);
      render();
    } else if (btn) {
      btn.disabled = true;
    }
    try {
      await work();
    } catch (error) {
      showError(err, error);
    } finally {
      if (itemId) {
        busyIds.delete(itemId);
        render();
      } else if (btn?.isConnected) {
        btn.disabled = false;
      }
    }
  }

  function setModalBusy(on) {
    modalBusy = on;
    for (const b of [form.querySelector('[type="submit"]'), root.querySelector("[data-sched-run]"), root.querySelector("[data-sched-delete]")]) {
      if (b) b.disabled = on;
    }
  }

  document.querySelectorAll("[data-sched-new]").forEach((btn) => btn.addEventListener("click", () => openModal(null)));
  root.querySelectorAll("[data-sched-close]").forEach((btn) => btn.addEventListener("click", () => modal.close()));
  root.querySelector("[data-detail-close]")?.addEventListener("click", () => closeDetail());
  root.querySelector("[data-detail-edit]")?.addEventListener("click", () => {
    const item = items.find((s) => s.id === openId);
    if (item) openModal(item);
  });
  for (const group of [triggerSeg, endSeg]) {
    group.addEventListener("click", (event) => {
      const btn = event.target.closest("button[value]");
      if (!btn) return;
      setSeg(group, btn.value);
      builderState();
      refreshPreview();
    });
    group.addEventListener("keydown", (event) => {
      if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
      const btns = [...group.querySelectorAll("button[value]")];
      const at = btns.findIndex((b) => b.classList.contains("on"));
      const next = btns[(at + (event.key === "ArrowRight" ? 1 : btns.length - 1)) % btns.length];
      event.preventDefault();
      next.focus();
      next.click();
    });
  }
  // `change` bubbles to the form listener below, which refreshes the preview.
  form.addEventListener("change", () => {
    builderState();
    refreshPreview();
  });

  list?.addEventListener("change", async (event) => {
    const input = event.target.closest("[data-pause]");
    if (!input) return;
    const item = items.find((s) => s.id === input.closest("[data-id]")?.getAttribute("data-id"));
    if (!item || busyIds.has(item.id)) return;
    const nextPaused = !input.checked;
    showError(err, "");
    busyIds.add(item.id);
    input.disabled = true;
    drawn.delete(list);
    try {
      await setPaused(item, nextPaused);
    } catch (error) {
      showError(err, error);
    } finally {
      busyIds.delete(item.id);
      render();
    }
  });

  list?.addEventListener("click", async (event) => {
    const row = event.target.closest("[data-id]");
    if (!row) return;
    const item = items.find((s) => s.id === row.getAttribute("data-id"));
    if (!item) return;
    if (event.target.closest("a, label, input")) return;
    const btn = event.target.closest("[data-act]");
    const act = btn?.getAttribute("data-act") || "open";
    showError(err, "");
    if (act === "edit") {
      if (!busyIds.has(item.id)) openModal(item);
    } else if (act === "run") await busy(btn, () => runNow(item, err), item.id);
    else if (act === "check") await busy(btn, () => checkNow(item), item.id);
    else if (act === "delete") await busy(btn, () => removeTask(item), item.id);
    else if (act === "open" && (btn || !event.target.closest("button"))) await toggleDetail(item);
  });

  upcoming?.addEventListener("click", async (event) => {
    const btn = event.target.closest("[data-upcoming]");
    const item = btn && items.find((s) => s.id === btn.getAttribute("data-upcoming"));
    if (item && openId !== item.id) await toggleDetail(item);
  });

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (modalBusy) return;
    showError(formErr, "");
    const target = editing;
    setModalBusy(true);
    if (target) busyIds.add(target.id);
    try {
      const data = payload();
      const saved = target
        ? taskAck(await api("/schedules/" + encodeURIComponent(target.id), { method: "PATCH", body: data }), target.id)
        : await postTask(data);
      listGen += 1;
      replaceItem(saved);
      if (target) busyIds.delete(target.id);
      render();
      modal.close();
      const open = items.find((s) => s.id === openId);
      if (open) await refreshDetail(open);
    } catch (error) {
      showError(formErr, error);
    } finally {
      if (target) busyIds.delete(target.id);
      setModalBusy(false);
      render();
    }
  });

  root.querySelector("[data-sched-run]")?.addEventListener("click", async () => {
    if (!editing || modalBusy || busyIds.has(editing.id)) return;
    const target = editing;
    showError(formErr, "");
    setModalBusy(true);
    busyIds.add(target.id);
    render();
    try {
      await runNow(target, formErr);
    } catch (error) {
      showError(formErr, error);
    } finally {
      busyIds.delete(target.id);
      setModalBusy(false);
      render();
    }
  });

  root.querySelector("[data-sched-delete]")?.addEventListener("click", async () => {
    if (!editing || modalBusy || busyIds.has(editing.id)) return;
    const target = editing;
    setModalBusy(true);
    busyIds.add(target.id);
    render();
    try {
      if (await removeTask(target)) modal.close();
    } catch (error) {
      showError(formErr, error);
    } finally {
      busyIds.delete(target.id);
      setModalBusy(false);
      render();
    }
  });

  fillSelects();
  render();

  const running = (status) => status === "running" || status === "queued";
  function due(item) {
    if (running(item.last_status)) return true;
    const next = toDate(item.watch?.next_check_at || item.next_fire_at);
    return isActive(item) && next && next <= Date.now();
  }

  async function poll(force = false) {
    if (document.hidden) return;
    updateClocks();
    const day = window.fuseTime.dayNumber(Date.now());
    if (today !== day) {
      today = day;
      render();
      if (openData) renderDetail(items.find((s) => s.id === openId), openData);
    }
    if (polling) return;
    // Keep the 15 s cadence for live work, but check idle lists only once a minute.
    const liveFires = openData?.fires?.some((f) => running(f.status));
    if (!force && idleTicks && !liveFires && !(openId && !openData) && !items.some(due)) {
      idleTicks--;
      return;
    }
    polling = true;
    const gen = ++listGen;
    try {
      const data = await api("/schedules");
      if (gen !== listGen || !Array.isArray(data.schedules)) return;
      const changed = JSON.stringify(items) !== JSON.stringify(data.schedules);
      idleTicks = changed ? 0 : 3;
      items = data.schedules;
      const open = items.find((s) => s.id === openId);
      if (openId && !open) return closeDetail();
      if (changed) render();
      else renderUpcoming();
      if (!open || detailController) return;
      // Older fires can finish independently of the task's latest status.
      if (!openData || open.updated_at !== openData.updated_at || open.last_status !== openData.last_status ||
          open.next_fire_at !== openData.next_fire_at || liveFires || Date.now() - detailAt >= 120000) {
        await refreshDetail(open);
      } else if (changed) renderDetail(open, openData);
    } catch (_) {
      idleTicks = 3;
    } finally {
      polling = false;
    }
  }
  setInterval(poll, 15000);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden) poll(true);
  });
})();
