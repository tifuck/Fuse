/* Admin tool telemetry: fetches /admin/telemetry.json for the chosen range and
   filters, and paints the summary, the outcome chart (plain SVG), the direct vs
   run_code strip, the tabbed breakdown and the cause/dimension panels. A
   clicked issue loads real failure samples from /admin/tool-failures.
   Rates and deltas arrive as fractions (0.05 = 5%). Relies on escapeText()
   from app.js. */
(() => {
  const root = document.querySelector("[data-telemetry-dashboard]");
  if (!root) return;

  const $ = (sel) => root.querySelector(sel);
  const esc = (s) => escapeText(s == null ? "" : String(s));
  const compactFmt = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
  const intFmt = new Intl.NumberFormat();
  const RANGES = ["6h", "24h", "7d", "30d", "90d", "1y"];
  const RANGE_TEXT = { "6h": "Last 6 hours", "24h": "Last 24 hours", "7d": "Last 7 days", "30d": "Last 30 days", "90d": "Last 90 days", "1y": "Last year" };
  const FILTERS = ["tool", "phase", "model", "mode", "agent", "os", "cause"];
  const FILTER_OPTIONS = { tool: "tools", phase: "phases", model: "models", mode: "modes", agent: "agents", os: "oses", cause: "causes" };
  const FILTER_ALL = { tool: "tools", phase: "phases", model: "models", mode: "modes", agent: "agents", os: "OS", cause: "causes" };
  const STATUSES = ["ok", "error", "exit", "refused", "not_run", "interrupted", "moved"];
  const STATUS_TEXT = { ok: "OK", error: "Error", exit: "Non-zero exit", refused: "Refused", not_run: "Not run", interrupted: "Interrupted", moved: "Moved to background" };
  const PHASES = [["direct", "Direct"], ["code", "run_code"], ["code_bg", "run_code (bg)"], ["job", "Jobs"], ["agent", "Subagents"]];
  const PHASE_TEXT = Object.fromEntries(PHASES);
  const TABS = ["tools", "models", "matrix", "issues", "code", "jobs", "judge"];
  const DIMS = ["mode", "agent", "os", "source"];
  const MODES = ["volume", "failures", "rate"];
  const LOW_SAMPLE = 5;
  const WARN_RATE = 0.03;
  const BAD_RATE = 0.1;

  const state = { range: "7d", filters: Object.fromEntries(FILTERS.map((f) => [f, ""])), mode: "volume", line: false, tab: "tools", dim: "mode" };
  const sorts = {
    tools: { key: "calls", dir: -1 },
    models: { key: "calls", dir: -1 },
    issues: { key: "n", dir: -1 },
    code: { key: "n", dir: -1 },
    jobs: { key: "calls", dir: -1 },
  };
  const openIssues = new Set();
  const samples = new Map();
  const params = new URLSearchParams(location.search);
  if (RANGES.includes(params.get("range"))) state.range = params.get("range");
  FILTERS.forEach((f) => (state.filters[f] = (params.get(f) || "").slice(0, 200)));
  if (MODES.includes(params.get("chart"))) state.mode = params.get("chart");
  if (params.get("line") === "1") state.line = true;
  if (TABS.includes(params.get("view"))) state.tab = params.get("view");
  if (DIMS.includes(params.get("dim"))) state.dim = params.get("dim");

  let data = null;
  let controller = null;

  /* —— Formatting —— */
  function cssVar(name) {
    return getComputedStyle(root).getPropertyValue(name).trim() || "#888";
  }
  const compact = (n) => compactFmt.format(Number(n) || 0);
  const int = (n) => intFmt.format(Number(n) || 0);
  const isNum = (n) => n !== null && n !== undefined && Number.isFinite(Number(n));
  function pct(frac, digits = 1) {
    if (!isNum(frac)) return "—";
    return (Number(frac) * 100).toFixed(digits).replace(/\.0+$/, "").replace(/(\.\d)0$/, "$1") + "%";
  }
  function ms(v) {
    if (!isNum(v)) return "—";
    const n = Number(v);
    if (n >= 60000) return (n / 60000).toFixed(1).replace(/\.0$/, "") + "m";
    if (n >= 1000) return (n / 1000).toFixed(n >= 10000 ? 0 : 1).replace(/\.0$/, "") + "s";
    return Math.round(n) + "ms";
  }
  function when(value, opts) {
    const d = new Date(value);
    return Number.isNaN(d.getTime()) ? "" : d.toLocaleString([], opts);
  }
  function ago(value) {
    const t = new Date(value).getTime();
    if (!t) return "";
    const s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / 86400) + "d ago";
  }
  function tickLabel(at) {
    if (state.range === "6h" || state.range === "24h") return when(at, { hour: "numeric", minute: "2-digit" });
    if (state.range === "7d") return when(at, { weekday: "short", hour: "numeric" });
    return when(at, { month: "short", day: "numeric" });
  }
  function bucketLabel(at) {
    const start = new Date(at);
    if (data.range.bucket === "day") return start.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" });
    return `${start.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric" })}, ${start.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}`;
  }
  const label = (s) => String(s == null ? "" : s).replace(/_/g, " ");
  const bucketMs = () => (data.range.bucket === "day" ? 86400000 : 3600000);
  function rateClass(r) {
    if (!isNum(r)) return "tm-rate-none";
    return r >= BAD_RATE ? "tm-rate-bad" : r >= WARN_RATE ? "tm-rate-warn" : "";
  }
  const rateCell = (r) => `<span class="${rateClass(r)}">${pct(r)}</span>`;
  const latCell = (r) => `${ms(r.avg_ms)}<small>p95 ${ms(r.p95_ms)}</small>`;
  const total = (rows, key) => rows.reduce((a, r) => a + (Number(r[key]) || 0), 0);

  /* —— State, URL and controls —— */
  function query() {
    const q = new URLSearchParams({ range: state.range });
    FILTERS.forEach((f) => state.filters[f] && q.set(f, state.filters[f]));
    return q;
  }
  function syncUrl() {
    const q = query();
    q.get("range") === "7d" && q.delete("range");
    state.mode !== "volume" && q.set("chart", state.mode);
    state.line && q.set("line", "1");
    state.tab !== "tools" && q.set("view", state.tab);
    state.dim !== "mode" && q.set("dim", state.dim);
    history.replaceState(null, "", location.pathname + (q.toString() ? "?" + q : "") + location.hash);
    $("[data-tm-json]").href = "/admin/telemetry.json?" + query();
  }
  function syncPressed(group, attr, value) {
    if (!group) return;
    group.querySelectorAll(`[${attr}]`).forEach((b) => {
      const on = b.getAttribute(attr) === value;
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }
  function syncControls() {
    syncPressed($("[data-tm-range]"), "data-range", state.range);
    syncPressed($("[data-chart-mode]"), "data-mode", state.mode);
    syncPressed($("[data-dims]"), "data-dim", state.dim);
    $("[data-tm-line]").checked = state.line;
    $("[data-tm-line]").closest(".tm-check").hidden = state.mode === "rate";
    root.querySelectorAll("[data-tm-filter]").forEach((s) => {
      s.value = state.filters[s.dataset.tmFilter];
      s.classList.toggle("is-set", !!s.value);
    });
    $("[data-tm-reset]").hidden = !FILTERS.some((f) => state.filters[f]);
    root.querySelectorAll("[data-tab]").forEach((b) => {
      const on = b.dataset.tab === state.tab;
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
      b.tabIndex = on ? 0 : -1;
    });
  }
  function setFilter(name, value) {
    state.filters[name] = state.filters[name] === value ? "" : value;
    load();
  }

  $("[data-tm-range]").addEventListener("click", (e) => {
    const b = e.target.closest("[data-range]");
    if (!b || b.dataset.range === state.range) return;
    state.range = b.dataset.range;
    load();
  });
  root.querySelectorAll("[data-tm-filter]").forEach((s) =>
    s.addEventListener("change", () => {
      state.filters[s.dataset.tmFilter] = s.value;
      load();
    })
  );
  $("[data-tm-reset]").addEventListener("click", () => {
    FILTERS.forEach((f) => (state.filters[f] = ""));
    load();
  });
  $("[data-chart-mode]").addEventListener("click", (e) => {
    const b = e.target.closest("[data-mode]");
    if (!b || b.dataset.mode === state.mode) return;
    state.mode = b.dataset.mode;
    syncControls();
    syncUrl();
    if (data) plot.render(true);
  });
  $("[data-tm-line]").addEventListener("change", (e) => {
    state.line = e.target.checked;
    syncUrl();
    if (data) plot.render(true);
  });
  $("[data-dims]").addEventListener("click", (e) => {
    const b = e.target.closest("[data-dim]");
    if (!b || b.dataset.dim === state.dim) return;
    state.dim = b.dataset.dim;
    syncControls();
    syncUrl();
    if (data) renderDims();
  });
  function selectTab(tab) {
    state.tab = tab;
    syncControls();
    syncUrl();
    if (data) renderPanel();
  }
  $("[data-tabs]").addEventListener("click", (e) => {
    const b = e.target.closest("[data-tab]");
    if (b && b.dataset.tab !== state.tab) selectTab(b.dataset.tab);
  });
  $("[data-tabs]").addEventListener("keydown", (e) => {
    const tabs = [...root.querySelectorAll("[data-tab]")];
    const i = tabs.indexOf(document.activeElement);
    const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1 }[e.key];
    if (i < 0 || to === undefined) return;
    const next = tabs[(to + tabs.length) % tabs.length];
    e.preventDefault();
    next.focus();
    selectTab(next.dataset.tab);
  });

  /* —— Header and options —— */
  function renderCaption() {
    const st = data.storage || {};
    const keep = st.hourly_days ? `${st.hourly_days}d hourly · ${st.daily_days}d daily` : "";
    const active = FILTERS.filter((f) => state.filters[f]).map((f) => `${f}: ${state.filters[f]}`);
    $("[data-tm-caption]").innerHTML =
      `<b>${esc(RANGE_TEXT[data.range.id] || data.range.id)}</b> · ${int(data.kpis.calls)} calls` +
      (active.length ? ` · ${esc(active.join(", "))}` : "") +
      (keep ? ` · kept ${esc(keep)}` : "") +
      ` · updated ${esc(ago(data.generated_at))}`;
  }
  function renderOptions() {
    root.querySelectorAll("[data-tm-filter]").forEach((sel) => {
      const f = sel.dataset.tmFilter;
      const list = ((data.options || {})[FILTER_OPTIONS[f]] || []).map((o) => (typeof o === "string" ? o : o.id || o.name || ""));
      const cur = state.filters[f];
      if (cur && !list.includes(cur)) list.unshift(cur);
      sel.innerHTML =
        `<option value="">All ${esc(FILTER_ALL[f])}</option>` +
        list.filter(Boolean).map((o) => `<option value="${esc(o)}">${esc(f === "phase" ? PHASE_TEXT[o] || o : f === "cause" ? label(o) : o)}</option>`).join("");
      sel.value = cur;
    });
  }

  /* —— Summary —— */
  // Lower is better for rates; calls are neutral.
  function badge(delta, { unit = "%", good = null } = {}) {
    if (!isNum(delta)) return { text: "", cls: "" };
    const n = Number(delta) * 100;
    const size = Math.abs(n) >= 100 ? Math.abs(n).toFixed(0) : Math.abs(n).toFixed(1).replace(/\.0$/, "");
    let cls = "flat";
    if (Math.abs(n) >= 0.5) cls = good ? ((n > 0) === (good === "up") ? "good" : "bad") : "moved";
    return { text: `${n > 0 ? "↑" : n < 0 ? "↓" : "→"} ${size}${unit}`, cls };
  }
  function setStat(id, value, sub, b, title = "") {
    const el = root.querySelector(`[data-kpi="${id}"]`);
    el.querySelector("[data-kpi-value]").innerHTML = value;
    el.querySelector("[data-kpi-sub]").textContent = sub || "\u00a0";
    const d = el.querySelector("[data-kpi-delta]");
    d.textContent = b.text;
    d.className = "uz-badge " + b.cls;
    d.hidden = !b.text;
    d.title = b.text ? "Change from the previous period" : "";
    el.title = title;
  }
  function renderStats() {
    const k = data.kpis;
    const none = { text: "", cls: "" };
    const empty = !k.calls;
    setStat("calls", int(k.calls), empty ? "No calls in this window" : `${int(k.ran)} ran · ${int(k.not_run + k.refused)} blocked`, badge(k.calls_delta), `${int(k.ok)} ok, ${int(k.error)} error, ${int(k.exit)} non-zero exit`);
    setStat("failure", pct(k.failure_rate), empty ? "" : `${int(k.error)} errors of ${int(k.ran)} ran`, badge(k.failure_rate_delta, { unit: " pts", good: "down" }), "Errors over calls that ran");
    setStat("exit", pct(k.exit_rate), empty ? "" : `${int(k.exit)} non-zero exits`, badge(k.exit_rate_delta, { unit: " pts", good: "down" }), "Commands that ran and exited non-zero");
    setStat("repeat", pct(k.repeat_rate), empty ? "" : `${int(k.repeats)} repeated failures`, badge(k.repeat_rate_delta, { unit: " pts", good: "down" }), "Failures repeated after the same failure");
    setStat("p95", ms(k.p95_ms), empty ? "" : `p50 ${ms(k.p50_ms)} · avg ${ms(k.avg_ms)}`, none, "Estimated from latency buckets");
  }

  /* —— Outcome chart —— */
  const plot = (() => {
    const el = $("[data-plot]");
    const tip = $("[data-tip]");
    let touched = false;
    let drawnW = 0;
    el.addEventListener("touchstart", () => (touched = true), { passive: true });

    function hide() {
      el.classList.remove("is-hovering");
      el.querySelectorAll(".col.is-hot").forEach((c) => c.classList.remove("is-hot"));
      tip.hidden = true;
    }
    function place(anchor, ev) {
      const wrap = el.parentElement.getBoundingClientRect();
      const box = anchor.getBoundingClientRect();
      let x = (ev && ev.clientX ? ev.clientX : box.left + box.width / 2) - wrap.left + 14;
      if (x + tip.offsetWidth > wrap.width - 4) x = x - tip.offsetWidth - 28;
      tip.style.left = Math.max(4, x) + "px";
      tip.style.top = Math.max(4, Math.min((ev && ev.clientY ? ev.clientY - wrap.top : 40) - tip.offsetHeight / 2, wrap.height - tip.offsetHeight - 4)) + "px";
    }
    function show(col, ev) {
      const p = data.series[Number(col.dataset.i)];
      if (!p) return;
      el.classList.add("is-hovering");
      el.querySelectorAll(".col.is-hot").forEach((c) => c !== col && c.classList.remove("is-hot"));
      col.classList.add("is-hot");
      const start = new Date(p.at).getTime();
      const deploys = (data.deploys || []).filter((d) => {
        const t = new Date(d.at).getTime();
        return t >= start && t < start + bucketMs();
      });
      tip.innerHTML =
        `<strong>${esc(bucketLabel(p.at))}</strong><span class="head">${esc(int(p.calls))} calls · failure ${esc(pct(p.failure_rate))}${p.repeats ? ` · ${int(p.repeats)} repeats` : ""}</span>` +
        STATUSES.filter((s) => p[s])
          .map((s) => `<span class="line"><i class="uz-dot" style="background:${cssVar("--tm-" + s)}"></i><span>${esc(STATUS_TEXT[s])}</span><b>${esc(int(p[s]))} · ${p.calls ? Math.round((p[s] * 100) / p.calls) : 0}%</b></span>`)
          .join("") +
        deploys.map((d) => `<span class="dep-note">deploy ${esc(String(d.sha).slice(0, 7))}</span>`).join("");
      tip.hidden = false;
      place(col, ev);
    }
    function showDeploy(g) {
      hide();
      tip.innerHTML = `<strong>Deploy ${esc(g.dataset.sha)}</strong><span class="head">${esc(when(g.dataset.at, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }))}</span>`;
      tip.hidden = false;
      place(g);
    }
    el.addEventListener("mousemove", (ev) => {
      if (touched) return;
      const dep = ev.target.closest(".dep");
      if (dep) return showDeploy(dep);
      const col = ev.target.closest(".col");
      col ? show(col, ev) : hide();
    });
    el.addEventListener("mouseleave", () => !touched && hide());
    el.addEventListener("click", (ev) => {
      const col = ev.target.closest(".col");
      col ? show(col, ev) : hide();
    });
    el.addEventListener("focusin", (ev) => {
      const dep = ev.target.closest(".dep");
      if (dep) return showDeploy(dep);
      const col = ev.target.closest(".col");
      if (col) show(col);
    });
    el.addEventListener("focusout", hide);
    // One tab stop for the bars (the newest); arrows walk them.
    el.addEventListener("keydown", (ev) => {
      const cols = [...el.querySelectorAll(".col")];
      const i = cols.indexOf(document.activeElement);
      const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: cols.length - 1 }[ev.key];
      if (i < 0 || to === undefined || !cols[to]) return;
      ev.preventDefault();
      cols[i].tabIndex = -1;
      cols[to].tabIndex = 0;
      cols[to].focus();
    });

    function niceMax(v) {
      if (v <= 0) return 1;
      const exp = Math.pow(10, Math.floor(Math.log10(v)));
      const step = [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((c) => v / exp <= c);
      return step * exp;
    }
    const compactAxis = (v) => compact(v);

    function render(force) {
      const w = Math.floor(el.clientWidth);
      const h = Math.floor(el.clientHeight);
      if (w < 80 || h < 80) return;
      if (!force && Math.abs(w - drawnW) < 4) return;
      drawnW = w;
      hide();
      const points = data.series || [];
      const rateMode = state.mode === "rate";
      const stack = state.mode === "failures" ? STATUSES.filter((s) => s !== "ok") : STATUSES;
      const k = data.kpis;
      $("[data-chart-title]").textContent = rateMode ? "Failure rate" : state.mode === "failures" ? "Failures by outcome" : "Calls by outcome";
      $("[data-chart-sub]").textContent = `${int(k.calls)} calls · ${data.range.bucket} buckets`;
      renderLegend(stack, rateMode);
      const heightOf = (p) => (rateMode ? Number(p.failure_rate) || 0 : stack.reduce((a, s) => a + (Number(p[s]) || 0), 0));
      const max = Math.max(0, ...points.map(heightOf));
      if (!k.calls || !points.length || (!max && !(state.line && points.some((p) => p.failure_rate)))) {
        el.innerHTML = `<p class="uz-empty">${k.calls && !max ? "No failures in this window." : "No telemetry in this window yet."}</p>`;
        return;
      }
      const narrow = w < 560;
      const top = 14;
      const bottom = 24;
      const topV = rateMode ? niceMax(max) : niceMax(max);
      const maxRate = Math.max(0.01, ...points.map((p) => Number(p.failure_rate) || 0));
      const rateTop = niceMax(maxRate);
      const axisLeft = (v) => (rateMode ? pct(v, 0) : compactAxis(v));
      const labels = [0, 1, 2, 3, 4].map((i) => axisLeft((topV * i) / 4));
      const overlay = state.line && !rateMode;
      const left = Math.max(...labels.map((l) => l.length)) * 6.4 + 12;
      const right = overlay ? Math.max(...[0, 1, 2, 3, 4].map((i) => pct((rateTop * i) / 4, 0).length)) * 6.4 + 10 : 4;
      const width = Math.max(w, Math.ceil(points.length * (narrow ? 3 : 5) + left + right));
      const plotW = width - left - right;
      const plotH = h - top - bottom;
      const step = plotW / points.length;
      const barW = Math.max(2, Math.min(26, step * 0.66));
      const y = (v) => (v / topV) * plotH;
      const cx = (i) => left + i * step + step / 2;
      let svg = `<svg width="${width}" height="${h}" viewBox="0 0 ${width} ${h}" role="group" aria-label="${esc(rateMode ? "Failure rate" : "Calls by outcome")} over time">`;
      labels.forEach((l, i) => {
        const gy = Math.round(top + plotH - (plotH * i) / 4) + 0.5;
        svg += `<line class="grid${i ? "" : " base"}" x1="${left}" x2="${width - right}" y1="${gy}" y2="${gy}"/>`;
        svg += `<text class="axis" x="${left - 8}" y="${gy + 3.5}" text-anchor="end" aria-hidden="true">${esc(l)}</text>`;
        if (overlay) svg += `<text class="axis right" x="${width - right + 8}" y="${gy + 3.5}" aria-hidden="true">${esc(pct((rateTop * i) / 4, 0))}</text>`;
      });
      const want = narrow ? 4 : Math.max(4, Math.min(8, Math.floor(plotW / 110)));
      const every = Math.max(1, Math.ceil(points.length / want));
      points.forEach((p, i) => {
        const x = left + i * step + (step - barW) / 2;
        const a11y = `${bucketLabel(p.at)}: ${int(p.calls)} calls, failure ${pct(p.failure_rate)}`;
        svg += `<g class="col" data-i="${i}" tabindex="${i === points.length - 1 ? 0 : -1}" role="graphics-symbol" aria-label="${esc(a11y)}">`;
        svg += `<rect class="hit" x="${left + i * step}" y="${top}" width="${step}" height="${plotH}"/>`;
        if (rateMode) {
          const bh = Math.max(Number(p.failure_rate) ? 1 : 0, y(Number(p.failure_rate) || 0));
          if (bh) svg += `<rect class="bar" x="${x}" y="${top + plotH - bh}" width="${barW}" height="${bh}" rx="1.5" fill="${cssVar("--tm-error")}" opacity="0.8"/>`;
        } else {
          let yy = top + plotH;
          const parts = stack.map((s) => [s, Number(p[s]) || 0]).filter(([, v]) => v);
          parts.forEach(([s, v], n) => {
            const bh = Math.max(1, y(v));
            yy -= bh;
            const r = n === parts.length - 1 ? Math.min(2, barW / 2, bh) : 0;
            const d = r
              ? `M${x} ${yy + bh} V${yy + r} Q${x} ${yy} ${x + r} ${yy} H${x + barW - r} Q${x + barW} ${yy} ${x + barW} ${yy + r} V${yy + bh} Z`
              : `M${x} ${yy + bh} V${yy} H${x + barW} V${yy + bh} Z`;
            svg += `<path class="bar" d="${d}" fill="${cssVar("--tm-" + s)}"/>`;
          });
        }
        svg += `</g>`;
        if (i % every === 0 && points.length - i > every * 0.4) {
          svg += `<text class="axis" x="${x + barW / 2}" y="${h - 6}" text-anchor="${i === 0 ? "start" : "middle"}" aria-hidden="true">${esc(tickLabel(p.at))}</text>`;
        }
      });
      if (overlay) {
        const ry = (v) => top + plotH - (v / rateTop) * plotH;
        const pts = points.map((p, i) => (isNum(p.failure_rate) ? [cx(i), ry(Number(p.failure_rate))] : null));
        let d = "";
        pts.forEach((pt, i) => (d += pt ? `${pts[i - 1] ? "L" : "M"}${pt[0].toFixed(1)} ${pt[1].toFixed(1)} ` : ""));
        svg += `<path class="rate-line" d="${d}" aria-hidden="true"/>`;
        if (step > 9) pts.forEach((pt) => (svg += pt ? `<circle class="rate-dot" cx="${pt[0].toFixed(1)}" cy="${pt[1].toFixed(1)}" r="2.2" aria-hidden="true"/>` : ""));
      }
      svg += deployMarks(points, left, step, top, plotH, width - right);
      svg += "</svg>";
      el.innerHTML = svg;
      if (width > w) el.scrollLeft = el.scrollWidth;
    }

    function deployMarks(points, left, step, top, plotH, maxX) {
      const first = new Date(points[0].at).getTime();
      const size = bucketMs();
      let svg = "";
      let lastLineX = -1e9;
      let lastLabelX = -1e9;
      (data.deploys || []).forEach((dep) => {
        const t = new Date(dep.at).getTime();
        if (!(t >= first)) return;
        const pos = (t - first) / size;
        if (pos > points.length) return;
        const x = left + Math.min(pos, points.length) * step;
        if (x - lastLineX < 6) return;
        lastLineX = x;
        const sha = String(dep.sha || "").slice(0, 7);
        const showLabel = x - lastLabelX > 68 && x + 52 <= maxX;
        if (showLabel) lastLabelX = x;
        svg += `<g class="dep" data-sha="${esc(sha)}" data-at="${esc(dep.at)}" tabindex="0" role="img" aria-label="Deploy ${esc(sha)} at ${esc(when(dep.at))}">` +
          `<rect x="${x - 4}" y="${top - 12}" width="8" height="${plotH + 12}" fill="transparent"/>` +
          `<line x1="${x}" x2="${x}" y1="${top - 4}" y2="${top + plotH}"/>` +
          (showLabel ? `<text x="${x + 3}" y="${top - 4}">${esc(sha)}</text>` : "") +
          `</g>`;
      });
      return svg;
    }
    return { render };
  })();

  function renderLegend(stack, rateMode) {
    const el = $("[data-legend]");
    el.innerHTML =
      (rateMode
        ? `<span><i class="uz-dot" style="background:${cssVar("--tm-error")}"></i>Failure rate</span>`
        : stack.map((s) => `<span><i class="uz-dot" style="background:${cssVar("--tm-" + s)}"></i><span class="n">${esc(STATUS_TEXT[s])}</span></span>`).join("")) +
      (state.line && !rateMode ? `<span><i class="uz-dot" style="background:${cssVar("--tm-rate")};height:2px;border-radius:0"></i>Failure rate (right axis)</span>` : "") +
      ((data.deploys || []).length ? `<span><i class="dep-key"></i>Deploy</span>` : "");
  }

  /* —— Latency and size facts (folded under the chart) —— */
  function renderFacts() {
    const k = data.kpis;
    const b = k.latency_buckets || {};
    const lat = [
      ["< 100 ms", b.lt100, "--uz-s3"],
      ["100 ms – 1 s", b.lt1s, "--uz-s1"],
      ["1 – 10 s", b.lt10s, "--uz-s4"],
      ["≥ 10 s", b.ge10s, "--uz-s2"],
    ];
    const sum = lat.reduce((a, r) => a + (Number(r[1]) || 0), 0);
    $("[data-lat-bar]").innerHTML = lat.filter((r) => r[1]).map((r) => `<span style="flex:${r[1]} 1 0;background:${cssVar(r[2])}" title="${esc(r[0])} ${int(r[1])}"></span>`).join("");
    $("[data-lat]").innerHTML = sum
      ? lat.map((r) => `<div><dt><i class="uz-dot" style="background:${cssVar(r[2])}"></i>${esc(r[0])}</dt><dd>${int(r[1])}<small>${pct(r[1] / sum, 0)}</small></dd></div>`).join("")
      : '<p class="uz-empty">No latency recorded in this window.</p>';
    const facts = [
      ["Slowest call", ms(k.max_ms)],
      ["Input size", compact(k.in_chars) + " chars"],
      ["Output size", compact(k.out_chars) + " chars"],
      ["Truncated outputs", int(k.truncated)],
    ];
    if (k.ran) facts.push(["Truncated share", pct(k.truncated / k.ran)]);
    $("[data-facts]").innerHTML = facts.map(([n, v]) => `<div><dt>${esc(n)}</dt><dd>${esc(v)}</dd></div>`).join("");
  }

  /* —— Direct vs run_code —— */
  function renderPhases() {
    const split = data.phase_split || {};
    $("[data-phases]").innerHTML = PHASES.map(([id, name]) => {
      const r = split[id] || {};
      const calls = Number(r.calls) || 0;
      const on = state.filters.phase === id;
      return `<button type="button" class="tm-phase${calls ? "" : " is-empty"}" data-phase="${esc(id)}" aria-pressed="${on}" title="${on ? "Clear" : "Filter by"} ${esc(name)}">
        <span class="tm-phase-name"><b>${esc(name)}</b><span>${on ? "filtered" : ""}</span></span>
        <span class="tm-phase-calls">${int(calls)}<small class="uz-sub"> calls</small></span>
        <dl><div><dt>Failure</dt><dd>${rateCell(r.failure_rate)}</dd></div>
        <div><dt>Exit</dt><dd>${pct(r.exit_rate)}</dd></div>
        <div><dt>Avg</dt><dd>${ms(r.avg_ms)}</dd></div>
        <div><dt>p95</dt><dd>${ms(r.p95_ms)}</dd></div></dl>
      </button>`;
    }).join("");
  }
  $("[data-phases]").addEventListener("click", (e) => {
    const b = e.target.closest("[data-phase]");
    if (b) setFilter("phase", b.dataset.phase);
  });

  /* —— Tables —— */
  function sorted(tab, rows) {
    const s = sorts[tab];
    const val = (r) => {
      const v = r[s.key];
      return typeof v === "string" ? v.toLowerCase() : isNum(v) ? Number(v) : -1;
    };
    return rows.slice().sort((a, b) => {
      const x = val(a);
      const y = val(b);
      return (x < y ? -1 : x > y ? 1 : 0) * s.dir || (Number(b.calls ?? b.n) || 0) - (Number(a.calls ?? a.n) || 0);
    });
  }
  function head(tab, cols) {
    const s = sorts[tab];
    return `<thead><tr>${cols
      .map(([key, name, cls]) => {
        const sort = key ? ` aria-sort="${s.dir < 0 ? "descending" : "ascending"}"` : "";
        const inner = key ? `<button type="button" data-sort="${esc(key)}"${s.key === key ? sort : ""}>${esc(name)}</button>` : esc(name);
        return `<th scope="col" class="${cls || ""}">${inner}</th>`;
      })
      .join("")}</tr></thead>`;
  }
  const empty = (cols, text) => `<tr><td colspan="${cols}" class="uz-empty">${esc(text)}</td></tr>`;
  const NO_DATA = "No telemetry in this window yet.";
  const filterLink = (field, value, text) =>
    `<button type="button" class="tm-link${state.filters[field] === value ? " is-on" : ""}" data-filter="${esc(field)}" data-value="${esc(value)}" title="${state.filters[field] === value ? "Clear filter" : "Filter by " + esc(value)}">${esc(text == null ? value : text)}</button>`;

  function toolsTable() {
    const cols = [["tool", "Tool"], ["calls", "Calls", "num"], ["direct_calls", "Direct / run_code", "num"], ["failure_rate", "Failure", "num"], ["exit_rate", "Exit", "num"], ["repeats", "Repeats", "num"], ["avg_ms", "Avg / p95", "num"]];
    const rows = sorted("tools", data.tools || []);
    return `<table class="uz-table tm-table">${head("tools", cols)}<tbody>${
      rows.length
        ? rows.map((r) => `<tr>
          <td>${filterLink("tool", r.tool)}</td>
          <td class="num">${int(r.calls)}</td>
          <td class="num tm-split" title="direct failure ${esc(pct(r.direct_failure_rate))} · run_code failure ${esc(pct(r.code_failure_rate))}">${int(r.direct_calls)} / ${int(r.code_calls)}<small>${esc(pct(r.direct_failure_rate))} / ${esc(pct(r.code_failure_rate))} fail</small></td>
          <td class="num">${rateCell(r.failure_rate)}</td>
          <td class="num">${pct(r.exit_rate)}</td>
          <td class="num">${int(r.repeats)}</td>
          <td class="num">${latCell(r)}</td></tr>`).join("")
        : empty(cols.length, NO_DATA)
    }</tbody></table>`;
  }
  function modelsTable() {
    const cols = [["model", "Model"], ["calls", "Calls", "num"], ["failure_rate", "Failure", "num"], ["exit_rate", "Exit", "num"], ["repeat_rate", "Repeat", "num"], ["tips_per_100", "Tips / 100 run_code", "num"], ["avg_ms", "Avg / p95", "num"]];
    const rows = sorted("models", data.models || []);
    return `<table class="uz-table tm-table">${head("models", cols)}<tbody>${
      rows.length
        ? rows.map((r) => `<tr>
          <td><span class="uz-name">${filterLink("model", r.model)}${r.family ? `<small>${esc(r.family)}</small>` : ""}</span></td>
          <td class="num">${int(r.calls)}</td>
          <td class="num">${rateCell(r.failure_rate)}</td>
          <td class="num">${pct(r.exit_rate)}</td>
          <td class="num">${pct(r.repeat_rate)}</td>
          <td class="num" title="${int(r.tips)} tips over ${int(r.run_code_calls)} run_code calls">${isNum(r.tips_per_100) ? Number(r.tips_per_100).toFixed(1).replace(/\.0$/, "") : "—"}<small>${int(r.run_code_calls)} run_code</small></td>
          <td class="num">${latCell(r)}</td></tr>`).join("")
        : empty(cols.length, NO_DATA)
    }</tbody></table>`;
  }
  function matrixTable() {
    const m = data.tool_model_matrix || { tools: [], models: [], cells: {} };
    if (!m.tools.length || !m.models.length) return `<p class="uz-empty">${NO_DATA}</p>`;
    const err = cssVar("--tm-error");
    const cell = (c) => {
      if (!c || !c.calls) return '<div class="tm-cell none">·</div>';
      const n = Number(c.ran) || 0;
      const r = Number(c.failure_rate) || 0;
      const a = r ? Math.round(14 + Math.min(r / 0.5, 1) * 56) : 0;
      const bg = a ? `style="background:color-mix(in srgb, ${err} ${a}%, transparent)"` : "";
      return `<div class="tm-cell${n < LOW_SAMPLE ? " low" : ""}" ${bg} title="${esc(`${int(c.calls)} calls, ${int(c.ran)} ran, ${int(c.error)} errors, ${int(c.exit)} non-zero exits`)}"><b>${esc(pct(c.failure_rate, 0))}</b><small>n=${int(n)}</small></div>`;
    };
    return `<p class="uz-sub tm-note">Failure rate per tool and model. Faded cells have fewer than ${LOW_SAMPLE} runs.</p>
      <table class="uz-table tm-table tm-matrix"><thead><tr><th scope="col"></th>${m.models.map((x) => `<th scope="col" title="${esc(x)}">${esc(x)}</th>`).join("")}</tr></thead><tbody>${m.tools
        .map((t) => `<tr><th scope="row" title="${esc(t)}">${esc(t)}</th>${m.models.map((x) => `<td>${cell((m.cells[t] || {})[x])}</td>`).join("")}</tr>`)
        .join("")}</tbody></table>`;
  }
  const chips = (obj) => Object.entries(obj || {}).sort((a, b) => b[1] - a[1]).map(([k, v]) => `<span class="tm-pill">${esc(k)} <b>${esc(int(v))}</b></span>`).join("");
  function issuesTable() {
    const cols = [["sig", "Signature"], ["kind", "Kind / cause"], ["n", "Count", "num"], ["repeats", "Repeats", "num"], ["spread", "Spread"], ["first_at", "First seen"], ["last_at", "Last seen"]];
    const rows = sorted("issues", data.issues || []);
    return `<table class="uz-table tm-table">${head("issues", cols)}<tbody>${
      rows.length
        ? rows.map((r, i) => {
            const id = [r.tool, r.phase, r.kind, r.sig].join("|");
            const isOpen = openIssues.has(id);
            return `<tr class="tm-issue-row${isOpen ? " is-open" : ""}">
          <td><button type="button" class="tm-issue-toggle" data-issue="${esc(id)}" data-i="${i}" aria-expanded="${isOpen}" aria-controls="tm-drill-${i}">
            <svg class="uz-chev" viewBox="0 0 12 12" aria-hidden="true" width="12" height="12"><path d="M4.5 2.5 8 6l-3.5 3.5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>
            <span class="uz-name"><span class="tm-sig" title="${esc(r.sig)}">${esc(r.sig)}</span><small>${esc(r.tool)} · ${esc(PHASE_TEXT[r.phase] || r.phase)} · ${esc(label(r.status))}</small></span></button></td>
          <td><span class="uz-name"><span>${esc(label(r.kind))}</span>${r.likely_cause ? `<small><span class="tm-pill cause">${esc(label(r.likely_cause))}</span></small>` : ""}</span></td>
          <td class="num">${int(r.n)}</td>
          <td class="num">${int(r.repeats)}</td>
          <td>${r.spread ? `<span class="tm-pill spread-${esc(String(r.spread).replace(/[^a-z0-9]+/gi, "-").toLowerCase())}">${esc(label(r.spread))}</span>` : ""}</td>
          <td title="${esc(r.first_at)}">${esc(ago(r.first_at))}</td>
          <td title="${esc(r.last_at)}">${esc(ago(r.last_at))}</td></tr>
        <tr class="tm-drill" id="tm-drill-${i}" data-drill="${esc(id)}"${isOpen ? "" : " hidden"}><td colspan="${cols.length}"><div class="tm-drill-body">${isOpen ? drillHtml(r, id) : ""}</div></td></tr>`;
          }).join("")
        : empty(cols.length, "No issues in this window.")
    }</tbody></table>`;
  }
  function issueById(id) {
    return (data.issues || []).find((r) => [r.tool, r.phase, r.kind, r.sig].join("|") === id);
  }
  function drillHtml(r, id) {
    const models = Object.entries(r.models || {}).sort((a, b) => b[1].n - a[1].n);
    let html = `<div class="tm-chips">${models.map(([m, v]) => `<span class="tm-pill" title="${int(v.n)} of ${int(v.of)} calls">${esc(m)} <b>${esc(pct(v.rate, 0))}</b></span>`).join("")}${chips(r.modes)}${chips(r.os)}</div>`;
    const s = samples.get(id);
    if (!s) html += '<p class="uz-sub">Loading failure samples…</p>';
    else if (s.error) html += `<p class="uz-sub">Failure samples could not be loaded.</p>`;
    else if (!s.rows.length) html += '<p class="uz-sub">No logged failure samples for this issue.</p>';
    else
      html += `<ul class="tm-samples">${s.rows
        .map((x) => {
          const args = typeof x.arguments === "string" ? x.arguments : x.arguments == null ? "" : JSON.stringify(x.arguments);
          return `<li class="tm-sample"><div class="tm-sample-head"><b>${esc(when(x.created_at, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit" }))}</b><span>${esc(x.model)}</span><span>${esc(PHASE_TEXT[x.phase] || x.phase)}</span><span>${esc(ms(x.latency_ms))}</span></div>
            ${x.error ? `<pre>${esc(String(x.error).slice(0, 600))}</pre>` : ""}${args ? `<pre class="args">${esc(args.slice(0, 500))}</pre>` : ""}</li>`;
        })
        .join("")}</ul>`;
    return html;
  }
  async function loadSamples(id) {
    const r = issueById(id);
    if (!r || samples.has(id)) return;
    const q = new URLSearchParams({ limit: "10", hours: String(data.range.hours || 168), tool: r.tool, kind: r.kind });
    if (state.filters.model) q.set("model", state.filters.model);
    try {
      const res = await fetch("/admin/tool-failures?" + q);
      if (res.status === 401) return location.assign("/login");
      if (!res.ok) throw new Error("failures");
      samples.set(id, { rows: (await res.json()).recent || [] });
    } catch (err) {
      samples.set(id, { error: true });
    }
    const row = [...root.querySelectorAll("[data-drill]")].find((x) => x.dataset.drill === id);
    if (row && !row.hidden) row.querySelector(".tm-drill-body").innerHTML = drillHtml(r, id);
  }
  function codeTable() {
    const notes = data.notes || [];
    const cols = [["key", "Note"], ["tool", "Tool"], ["kind", "Kind"], ["n", "Count", "num"], ["models", "Top models"]];
    const rows = sorted("code", notes);
    return `<dl class="tm-kv"><div><dt>Harness tips and notes</dt><dd>${int(total(notes, "n"))}</dd></div><div><dt>Distinct notes</dt><dd>${int(notes.length)}</dd></div></dl>
      <table class="uz-table tm-table">${head("code", cols.map(([k, n, c]) => [k === "models" ? "" : k, n, c]))}<tbody>${
        rows.length
          ? rows.map((r) => {
              const top = Object.entries(r.by_model || {}).sort((a, b) => b[1] - a[1]).slice(0, 3);
              return `<tr><td class="wrap">${esc(label(r.key))}</td><td>${r.tool ? filterLink("tool", r.tool) : ""}</td><td>${esc(label(r.kind))}</td><td class="num">${int(r.n)}</td>
                <td><div class="tm-chips">${top.map(([m, v]) => `<span class="tm-pill">${esc(m)} <b>${esc(int(v))}</b></span>`).join("")}</div></td></tr>`;
            }).join("")
          : empty(cols.length, "No run_code notes in this window.")
      }</tbody></table>`;
  }
  function jobsTable() {
    const cols = [["tool", "Tool"], ["phase", "Phase"], ["calls", "Calls", "num"], ["failure_rate", "Failure", "num"], ["exit_rate", "Exit", "num"], ["interrupted", "Interrupted", "num"], ["avg_ms", "Avg / p95", "num"], ["max_ms", "Max", "num"]];
    const rows = sorted("jobs", data.jobs || []);
    return `<table class="uz-table tm-table">${head("jobs", cols)}<tbody>${
      rows.length
        ? rows.map((r) => `<tr><td>${filterLink("tool", r.tool)}</td><td>${esc(PHASE_TEXT[r.phase] || r.phase)}</td><td class="num">${int(r.calls)}</td><td class="num">${rateCell(r.failure_rate)}</td><td class="num">${pct(r.exit_rate)}</td><td class="num">${int(r.interrupted)}</td><td class="num">${latCell(r)}</td><td class="num">${ms(r.max_ms)}</td></tr>`).join("")
        : empty(cols.length, "No background jobs or subagents in this window.")
    }</tbody></table>`;
  }
  function judgeView() {
    const j = data.judge || {};
    if (!j.total) return '<p class="uz-empty">No judge verdicts in this window.</p>';
    const verdict = (v) => `<span class="tm-pill ${esc(String(v).toLowerCase())}">${esc(v)}</span>`;
    const byTool = j.by_tool || [];
    const recent = j.recent || [];
    return `<dl class="tm-kv">
        <div><dt>Verdicts</dt><dd>${int(j.total)}</dd></div><div><dt>Allow</dt><dd>${int(j.allow)}</dd></div><div><dt>Ask</dt><dd>${int(j.ask)}</dd></div>
        <div><dt>Deny</dt><dd>${int(j.deny)}</dd></div><div><dt>Cached</dt><dd>${int(j.cached)}</dd></div><div><dt>Avg time</dt><dd>${ms(j.avg_ms)}</dd></div></dl>
      <table class="uz-table tm-table"><thead><tr><th scope="col">Tool</th><th scope="col" class="num">Total</th><th scope="col" class="num">Allow</th><th scope="col" class="num">Ask</th><th scope="col" class="num">Deny</th></tr></thead><tbody>${
        byTool.length ? byTool.map((r) => `<tr><td>${esc(r.tool)}</td><td class="num">${int(r.total)}</td><td class="num">${int(r.allow)}</td><td class="num">${int(r.ask)}</td><td class="num">${int(r.deny)}</td></tr>`).join("") : empty(5, "No verdicts by tool.")
      }</tbody></table>
      <h3 class="tm-sub-h">Recent verdicts</h3>
      <table class="uz-table tm-table"><thead><tr><th scope="col">When</th><th scope="col">Tool</th><th scope="col">Verdict</th><th scope="col">Model</th><th scope="col" class="num">Dangerous</th><th scope="col" class="num">Secrets</th><th scope="col" class="num">Time</th><th scope="col">Reasons</th></tr></thead><tbody>${
        recent.length
          ? recent.map((r) => `<tr><td title="${esc(r.created_at)}">${esc(ago(r.created_at))}</td><td>${esc(r.tool)}</td><td>${verdict(r.verdict)}${r.answer ? `<small>${esc(r.answer)}</small>` : ""}</td><td>${esc(r.model)}</td><td class="num">${esc(pct(r.p_dangerous, 0))}</td><td class="num">${esc(pct(r.p_secrets, 0))}</td><td class="num">${ms(r.ms)}</td><td class="wrap">${esc(Array.isArray(r.reasons) ? r.reasons.join("; ") : r.reasons)}</td></tr>`).join("")
          : empty(8, "No recent verdicts.")
      }</tbody></table>`;
  }
  const VIEWS = { tools: toolsTable, models: modelsTable, matrix: matrixTable, issues: issuesTable, code: codeTable, jobs: jobsTable, judge: judgeView };

  function renderTabs() {
    const counts = { tools: (data.tools || []).length, models: (data.models || []).length, issues: (data.issues || []).length, code: (data.notes || []).length, jobs: (data.jobs || []).length, judge: (data.judge || {}).total || 0 };
    root.querySelectorAll("[data-tab]").forEach((b) => {
      const c = b.querySelector("[data-tab-count]");
      if (c) c.textContent = counts[b.dataset.tab] ? compact(counts[b.dataset.tab]) : "";
    });
  }
  function renderPanel() {
    const panel = $("[data-panel]");
    const scroll = panel.scrollLeft;
    panel.innerHTML = VIEWS[state.tab]();
    panel.scrollLeft = scroll;
    panel.setAttribute("aria-label", state.tab);
    if (state.tab === "issues") openIssues.forEach((id) => issueById(id) && loadSamples(id));
  }
  $("[data-panel]").addEventListener("click", (e) => {
    const sort = e.target.closest("[data-sort]");
    if (sort && sorts[state.tab]) {
      const s = sorts[state.tab];
      const key = sort.dataset.sort;
      s.dir = s.key === key ? -s.dir : key === "tool" || key === "model" || key === "sig" || key === "kind" || key === "key" || key === "phase" ? 1 : -1;
      s.key = key;
      return renderPanel();
    }
    const f = e.target.closest("[data-filter]");
    if (f) return setFilter(f.dataset.filter, f.dataset.value);
    const t = e.target.closest("[data-issue]");
    if (!t) return;
    const id = t.dataset.issue;
    const isOpen = !openIssues.has(id);
    isOpen ? openIssues.add(id) : openIssues.delete(id);
    t.setAttribute("aria-expanded", isOpen ? "true" : "false");
    const row = t.closest("tr");
    row.classList.toggle("is-open", isOpen);
    const drill = row.nextElementSibling;
    drill.hidden = !isOpen;
    if (isOpen) {
      drill.querySelector(".tm-drill-body").innerHTML = drillHtml(issueById(id), id);
      loadSamples(id);
    }
  });

  /* —— Cause, kind and other dimensions —— */
  function barList(rows, { field = "", kind = "" } = {}) {
    if (!rows.length) return '<p class="uz-empty">Nothing recorded.</p>';
    const max = Math.max(1, ...rows.map((r) => Number(r.n) || 0));
    return `<ul class="tm-bar-list ${kind}">${rows
      .map((r) => `<li class="tm-bar-item"><${field ? "button" : "span"}${field ? ` type="button" class="${state.filters[field] === r.key ? "is-on" : ""}" data-filter="${field}" data-value="${esc(r.key)}"` : ""} title="${esc(r.key)}">${esc(label(r.key))}</${field ? "button" : "span"}><b>${int(r.n)}</b><span class="tm-bar-track"><i style="width:${Math.max(2, ((Number(r.n) || 0) * 100) / max).toFixed(1)}%"></i></span></li>`)
      .join("")}</ul>`;
  }
  function renderCauses() {
    const cause = data.by_cause || [];
    const kind = data.by_kind || [];
    $("[data-cause-sub]").textContent = `${int(total(kind, "n") || total(cause, "n"))} failed calls in this window`;
    $("[data-causes]").innerHTML = `<div><h3>Likely cause</h3>${barList(cause.slice(0, 10), { field: "cause" })}</div><div><h3>Error kind</h3>${barList(kind.slice(0, 10), { kind: "kind" })}</div>`;
  }
  $("[data-causes]").addEventListener("click", (e) => {
    const f = e.target.closest("[data-filter]");
    if (f) setFilter(f.dataset.filter, f.dataset.value);
  });
  function renderDims() {
    const rows = data["by_" + state.dim] || [];
    const filterable = state.dim !== "source";
    $("[data-dim-sub]").textContent = { mode: "Interactive, background or other run modes", agent: "Which agent made the calls", os: "Operating system of the machine", source: "Model source or provider" }[state.dim];
    $("[data-dim-body]").innerHTML = rows.length
      ? `<table class="uz-table tm-table"><thead><tr><th scope="col">${esc(label(state.dim))}</th><th scope="col" class="num">Calls</th><th scope="col" class="num">Failure</th><th scope="col" class="num">Exit</th><th scope="col" class="num">Avg</th></tr></thead><tbody>${rows
          .map((r) => `<tr><td>${filterable ? filterLink(state.dim, r.key, label(r.key)) : esc(label(r.key))}</td><td class="num">${int(r.calls)}</td><td class="num">${rateCell(r.failure_rate)}</td><td class="num">${pct(r.exit_rate)}</td><td class="num">${ms(r.avg_ms)}</td></tr>`)
          .join("")}</tbody></table>`
      : `<p class="uz-empty">${NO_DATA}</p>`;
  }
  $("[data-dim-body]").addEventListener("click", (e) => {
    const f = e.target.closest("[data-filter]");
    if (f) setFilter(f.dataset.filter, f.dataset.value);
  });

  function paint() {
    renderCaption();
    renderOptions();
    syncControls();
    renderStats();
    plot.render(true);
    renderFacts();
    renderPhases();
    renderTabs();
    renderPanel();
    renderCauses();
    renderDims();
  }

  function setError(text) {
    const el = $("[data-tm-error]");
    el.textContent = text || "";
    el.hidden = !text;
  }
  function fail() {
    setError("Telemetry could not be loaded. Try again shortly.");
    $("[data-plot]").innerHTML = '<p class="uz-empty">Telemetry could not be loaded.</p>';
    root.querySelectorAll("[data-kpi-value]").forEach((el) => (el.textContent = "—"));
    root.querySelectorAll("[data-kpi-sub]").forEach((el) => (el.textContent = "Load failed"));
    root.querySelectorAll("[data-kpi-delta]").forEach((el) => (el.hidden = true));
  }

  let sampleKey = "";
  async function load() {
    const key = state.range + "|" + state.filters.model;
    if (key !== sampleKey) {
      samples.clear();
      sampleKey = key;
    }
    syncControls();
    syncUrl();
    if (controller) controller.abort();
    const own = (controller = new AbortController());
    const plotEl = $("[data-plot]");
    plotEl.setAttribute("aria-busy", "true");
    root.classList.add("is-loading");
    try {
      const r = await fetch("/admin/telemetry.json?" + query(), { signal: own.signal });
      if (r.status === 401) return location.assign("/login");
      if (r.status === 404) throw new Error("disabled");
      if (!r.ok) throw new Error("telemetry");
      const fresh = await r.json();
      if (own !== controller) return;
      data = fresh;
      setError("");
      paint();
    } catch (err) {
      if (err.name !== "AbortError" && own === controller) {
        data = null;
        fail();
      }
    } finally {
      if (own === controller) {
        plotEl.removeAttribute("aria-busy");
        root.classList.remove("is-loading");
      }
    }
  }

  if (typeof ResizeObserver !== "undefined") {
    let t = 0;
    new ResizeObserver(() => {
      if (!data) return;
      clearTimeout(t);
      t = setTimeout(() => plot.render(false), 100);
    }).observe($("[data-plot]"));
  }
  load();
})();
