/* Admin tool telemetry: builds the dashboard inside [data-telemetry-dashboard],
   fetches /admin/telemetry.json for the chosen range and filters, and paints
   the summary strip, the time-series chart (plain SVG), the phases, the
   tabbed breakdown and the cause/dimension panels. An opened issue loads real
   failure samples from /admin/tool-failures.
   Rates and deltas arrive as fractions (0.05 = 5%). Every string from the
   server goes through escapeText() (app.js) before it reaches innerHTML;
   class names and widths only ever come from the constants below or numbers. */
(() => {
  const root = document.querySelector("[data-telemetry-dashboard]");
  if (!root) return;

  const $ = (sel) => root.querySelector(sel);
  const esc = (s) => escapeText(s == null ? "" : String(s));
  const compactFmt = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
  const intFmt = new Intl.NumberFormat();
  const RANGES = ["6h", "24h", "7d", "30d", "90d", "1y"];
  const FILTERS = ["tool", "phase", "model", "mode", "agent", "os", "cause"];
  const FILTER_OPTIONS = { tool: "tools", phase: "phases", model: "models", mode: "modes", agent: "agents", os: "oses", cause: "causes" };
  const FILTER_TEXT = { tool: "Tool", phase: "Phase", model: "Model", mode: "Mode", agent: "Agent", os: "OS", cause: "Cause" };
  const FILTER_ALL = { tool: "tools", phase: "phases", model: "models", mode: "modes", agent: "agents", os: "OS", cause: "causes" };
  const STATUSES = ["ok", "error", "exit", "refused", "not_run", "interrupted", "moved"];
  const FAILURES = ["error", "exit", "refused", "not_run"];
  const STATUS_TEXT = { ok: "OK", error: "Error", exit: "Non-zero exit", refused: "Refused", not_run: "Not run", interrupted: "Interrupted", moved: "Moved to background" };
  const PHASES = [["direct", "Direct"], ["code", "run_code"], ["code_bg", "run_code (bg)"], ["job", "Jobs"], ["agent", "Subagents"]];
  const PHASE_TEXT = Object.fromEntries(PHASES);
  const VERDICTS = ["allow", "ask", "deny"];
  const LATENCY = [["lt100", "< 100 ms"], ["lt1s", "100 ms – 1 s"], ["lt10s", "1 s – 10 s"], ["ge10s", "≥ 10 s"]];
  const KPIS = [["calls", "Calls"], ["failure", "Failure rate"], ["exit", "Exit rate"], ["repeat", "Repeat rate"], ["p95", "Est. p95 latency"]];
  const TABS = [["tools", "Tools"], ["models", "Models"], ["matrix", "Tool × Model"], ["issues", "Issues"], ["code", "run_code health"], ["jobs", "Jobs & subagents"], ["judge", "Judge"]];
  const DIMS = [["mode", "Mode"], ["agent", "Agent"], ["os", "OS"], ["source", "Source"]];
  const MODES = [["volume", "Volume"], ["failures", "Failures"], ["rate", "Rates"]];
  const LOW_SAMPLE = 5;
  const WARN_RATE = 0.03;
  const BAD_RATE = 0.1;
  const NO_DATA = "No calls in this range.";

  const state = { range: "7d", filters: Object.fromEntries(FILTERS.map((f) => [f, ""])), mode: "volume", line: false, tab: "tools", dim: "mode" };
  const sorts = {
    tools: { key: "calls", dir: -1 },
    models: { key: "calls", dir: -1 },
    issues: { key: "n", dir: -1 },
    jobs: { key: "calls", dir: -1 },
  };
  const openIssues = new Set();
  const samples = new Map();
  const params = new URLSearchParams(location.search);
  const known = (list, v) => list.some(([id]) => id === v);
  if (RANGES.includes(params.get("range"))) state.range = params.get("range");
  FILTERS.forEach((f) => (state.filters[f] = (params.get(f) || "").slice(0, 200)));
  if (known(MODES, params.get("chart"))) state.mode = params.get("chart");
  if (params.get("line") === "1") state.line = true;
  if (known(TABS, params.get("view"))) state.tab = params.get("view");
  if (known(DIMS, params.get("dim"))) state.dim = params.get("dim");

  let data = null;
  let controller = null;
  // The page's actions sit in the bar, outside root.
  const jsonLink = document.querySelector("[data-tm-json]");
  const copyButton = document.querySelector("[data-tm-copy]");

  /* —— Shell: static markup, no server strings —— */
  const CHEV = '<svg class="uz-chev" viewBox="0 0 12 12" aria-hidden="true" width="12" height="12"><path d="M4.5 2.5 8 6l-3.5 3.5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>';
  const seg = (attr, items, cls, name) =>
    `<div class="uz-seg ${cls}" role="group" aria-label="${name}" data-${attr}s>${items.map(([id, text]) => `<button type="button" data-${attr}="${id}" aria-pressed="false">${text}</button>`).join("")}</div>`;
  root.innerHTML = `
  <header class="uz-bar">
    <p class="uz-sub facts" data-tm-caption aria-live="polite">&nbsp;</p>
    ${seg("range", RANGES.map((r) => [r, r]), "uz-range tm-range", "Time range")}
  </header>
  <div class="tm-filters" role="group" aria-label="Filters">
    ${FILTERS.map((f) => `<label class="uz-select"><span class="visually-hidden">${FILTER_TEXT[f]}</span><select data-tm-filter="${f}" aria-label="${FILTER_TEXT[f]}"><option value="">All ${FILTER_ALL[f]}</option></select></label>`).join("")}
    <button type="button" class="btn ghost sm" data-tm-clear hidden>Clear filters</button>
  </div>
  <p class="callout fault" role="alert" data-tm-error hidden></p>
  <section class="uz-stats tm-stats" aria-label="Summary">
    ${KPIS.map(([id, text]) => `<div class="uz-stat" data-kpi="${id}">
      <p class="uz-stat-top"><span>${text}</span><span class="uz-badge" data-kpi-delta hidden></span></p>
      <div class="tm-stat-row"><p class="uz-stat-value" data-kpi-value>—</p><div class="tm-stat-spark" data-kpi-spark></div></div>
      <p class="uz-stat-sub facts" data-kpi-sub>&nbsp;</p>
    </div>`).join("")}
  </section>
  <section class="uz-panel uz-chart-card tm-chart" aria-labelledby="tm-chart-title">
    <header class="uz-panel-head">
      <div><h2 id="tm-chart-title" data-chart-title>Calls by outcome</h2><p class="uz-sub facts" data-chart-sub>&nbsp;</p></div>
      <div class="uz-panel-tools">
        <label class="tm-check"><input type="checkbox" data-tm-line> <span>Failure rate</span></label>
        ${seg("mode", MODES, "uz-seg-sm", "Chart view")}
      </div>
    </header>
    <div class="uz-plot-wrap tm-plot-wrap">
      <div class="uz-plot" data-plot aria-busy="true"></div>
      <div class="uz-tip tm-tip" data-tip hidden></div>
    </div>
    <div class="uz-legend" data-legend></div>
    <div class="tm-strip" data-strip></div>
  </section>
  <section class="uz-panel" aria-labelledby="tm-phase-title">
    <header class="uz-panel-head">
      <div><h2 id="tm-phase-title">Execution phases</h2><p class="uz-sub">Jobs and subagents are not in the call count above.</p></div>
    </header>
    <div class="uz-table-wrap" data-phases></div>
  </section>
  <section class="uz-panel uz-breakdown" aria-label="Breakdown">
    <div class="uz-tabs" role="tablist" aria-label="Break down by" data-tabs>
      ${TABS.map(([id, text]) => `<button type="button" role="tab" id="tm-tab-${id}" data-tab="${id}" aria-selected="false" aria-controls="tm-panel">${text} <span data-tab-count></span></button>`).join("")}
    </div>
    <div class="uz-table-wrap tm-panel" id="tm-panel" role="tabpanel" data-panel></div>
  </section>
  <div class="uz-pair tm-pair">
    <section class="uz-panel" aria-labelledby="tm-cause-title">
      <header class="uz-panel-head"><div><h2 id="tm-cause-title">Failures by cause and kind</h2><p class="uz-sub" data-cause-sub>&nbsp;</p></div></header>
      <div class="tm-bars" data-causes></div>
    </section>
    <section class="uz-panel" aria-labelledby="tm-dim-title">
      <header class="uz-panel-head">
        <h2 id="tm-dim-title" data-dim-title>Calls by mode</h2>
        ${seg("dim", DIMS, "uz-seg-sm", "Dimension")}
      </header>
      <div class="uz-table-wrap" data-dim-body></div>
    </section>
  </div>
  <div class="uz-tip tm-pop" data-pop hidden></div>`;

  /* —— Formatting —— */
  const compact = (n) => compactFmt.format(Number(n) || 0);
  const int = (n) => intFmt.format(Number(n) || 0);
  const isNum = (n) => n !== null && n !== undefined && Number.isFinite(Number(n));
  const trim = (n, digits) => String(parseFloat(Number(n).toFixed(digits)));
  const pct = (frac, digits = 1) => (isNum(frac) ? trim(Number(frac) * 100, digits) + "%" : "—");
  const share = (n, of) => (of ? pct((Number(n) || 0) / of, 0) : "—");
  function ms(v) {
    if (!isNum(v)) return "—";
    const n = Number(v);
    if (n >= 60000) return trim(n / 60000, 1) + "m";
    if (n >= 1000) return trim(n / 1000, n >= 10000 ? 0 : 1) + "s";
    return Math.round(n) + "ms";
  }
  function when(value, opts) {
    const d = new Date(value);
    return Number.isNaN(d.getTime()) ? "" : d.toLocaleString([], opts);
  }
  const STAMP = { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" };
  function ago(value) {
    const t = new Date(value).getTime();
    if (!t) return "";
    const s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / 86400) + "d ago";
  }
  const isDay = () => data.range.bucket === "day";
  const bucketMs = () => (isDay() ? 86400000 : 3600000);
  // A day bucket is a UTC day, so its label must not shift with the viewer's zone.
  function bucketLabel(at) {
    if (isDay()) return when(at, { weekday: "short", month: "short", day: "numeric", timeZone: "UTC" }) + " (UTC)";
    return when(at, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  }
  const label = (s) => String(s == null ? "" : s).replace(/_/g, " ");
  function rateClass(r) {
    if (!isNum(r)) return "is-none";
    return r >= BAD_RATE ? "is-bad" : r >= WARN_RATE ? "is-warn" : "";
  }
  const total = (rows, key) => rows.reduce((a, r) => a + (Number(r[key]) || 0), 0);
  const maxOf = (rows, key, floor = 0) => Math.max(floor, ...rows.map((r) => Number(r[key]) || 0));

  /* —— Small visual parts —— */
  function meter(frac, cls = "") {
    const w = isNum(frac) && frac > 0 ? Math.max(3, Math.min(100, frac * 100)) : 0;
    return `<span class="tm-meter ${cls}"><i style="width:${w.toFixed(1)}%"></i></span>`;
  }
  // Rate with a bar scaled to the column's worst row (never tighter than 10%).
  const rateBar = (r, scale, cls = "") => `<span class="tm-rate ${cls} ${rateClass(r)}">${meter(isNum(r) ? r / scale : null)}<span>${pct(r)}</span></span>`;
  // parts: [colour class, value, name]
  function stackBar(parts, cls = "") {
    const live = parts.filter((p) => Number(p[1]) > 0);
    if (!live.length) return `<span class="tm-stack ${cls} is-empty"></span>`;
    return `<span class="tm-stack ${cls}" role="img" aria-label="${esc(live.map((p) => `${p[2]} ${int(p[1])}`).join(", "))}">${live
      .map((p) => `<i class="${p[0]}" style="flex:${Number(p[1])} 1 0" title="${esc(p[2])} ${int(p[1])}"></i>`)
      .join("")}</span>`;
  }
  const latCell = (r) => (isNum(r.avg_ms) || isNum(r.p95_ms) ? `${ms(r.avg_ms)} <i>/</i> ${ms(r.p95_ms)}` : "—");
  // Cells of a .facts row; empty ones are left out.
  const facts = (list) => [].concat(list).filter(Boolean).map((text) => `<span>${esc(text)}</span>`).join("");
  const emptyState = (text) => `<p class="uz-empty">${esc(text)}</p>`;
  const key = (cls, text) => `<span><i class="uz-dot ${cls}"></i><span class="n">${esc(text)}</span></span>`;

  function linePath(pts) {
    let d = "";
    let pen = false;
    pts.forEach((p) => {
      if (!p) return (pen = false);
      d += `${pen ? "L" : "M"}${p[0].toFixed(1)} ${p[1].toFixed(1)}`;
      pen = true;
    });
    return d;
  }
  function areaPath(pts, base) {
    let d = "";
    let run = [];
    const close = () => {
      if (run.length > 1) d += `M${run[0][0].toFixed(1)} ${base}` + run.map((p) => `L${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join("") + `L${run[run.length - 1][0].toFixed(1)} ${base}Z`;
      run = [];
    };
    pts.forEach((p) => (p ? run.push(p) : close()));
    close();
    return d;
  }
  // Stretches to its box: the strokes keep their width (vector-effect in CSS).
  function spark(values, cls) {
    const W = 100;
    const H = 28;
    // At most ~42 points: neighbours are averaged so a long window stays a readable shape.
    const per = Math.ceil(values.length / 42);
    const vals = [];
    for (let i = 0; i < values.length; i += per) vals.push(values.slice(i, i + per).reduce((a, v) => a + (Number(v) || 0), 0) / per);
    const max = Math.max(0, ...vals);
    if (!max || vals.length < 2) return `<svg class="tm-spark ${cls}" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true"><path class="flat" d="M0 ${H - 0.5}H${W}"/></svg>`;
    const pts = vals.map((v, i) => [(i / (vals.length - 1)) * W, H - 1 - (v / max) * (H - 4)]);
    return `<svg class="tm-spark ${cls}" viewBox="0 0 ${W} ${H}" preserveAspectRatio="none" aria-hidden="true"><path class="a" d="${areaPath(pts, H)}"/><path class="l" d="${linePath(pts)}"/></svg>`;
  }
  function latencySpark(buckets) {
    const vals = LATENCY.map(([id]) => Number((buckets || {})[id]) || 0);
    const max = Math.max(0, ...vals);
    return `<svg class="tm-spark tm-spark-bars" viewBox="0 0 100 28" preserveAspectRatio="none" aria-hidden="true">${vals
      .map((v, i) => {
        const h = max ? Math.max(v ? 2 : 1, (v / max) * 26) : 1;
        return `<rect class="k-${LATENCY[i][0]}${v ? "" : " zero"}" x="${i * 26}" y="${(28 - h).toFixed(1)}" width="22" height="${h.toFixed(1)}"/>`;
      })
      .join("")}</svg>`;
  }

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
    jsonLink.href = "/admin/telemetry.json?" + query();
  }
  function syncPressed(group, attr, value) {
    group.querySelectorAll(`[${attr}]`).forEach((b) => {
      const on = b.getAttribute(attr) === value;
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }
  const filterText = (f, v) => (f === "phase" ? PHASE_TEXT[v] || v : f === "cause" ? label(v) : v);
  function syncControls() {
    syncPressed($("[data-ranges]"), "data-range", state.range);
    syncPressed($("[data-modes]"), "data-mode", state.mode);
    syncPressed($("[data-dims]"), "data-dim", state.dim);
    $("[data-tm-line]").checked = state.line;
    $("[data-tm-line]").closest(".tm-check").hidden = state.mode === "rate";
    root.querySelectorAll("[data-tm-filter]").forEach((s) => {
      s.value = state.filters[s.dataset.tmFilter];
      s.classList.toggle("is-set", !!s.value);
      s.title = s.value ? filterText(s.dataset.tmFilter, s.value) : "";
    });
    $("[data-tm-clear]").hidden = !FILTERS.some((f) => state.filters[f]);
    root.querySelectorAll("[data-tab]").forEach((b) => {
      const on = b.dataset.tab === state.tab;
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
      b.tabIndex = on ? 0 : -1;
    });
    $("[data-panel]").setAttribute("aria-labelledby", "tm-tab-" + state.tab);
  }
  // Sets every pair, or clears them all when they are already the active slice.
  function setFilters(pairs) {
    const on = pairs.every(([f, v]) => state.filters[f] === v);
    pairs.forEach(([f, v]) => (state.filters[f] = on ? "" : v));
    load();
  }
  function filterClick(e) {
    const f = e.target.closest("[data-filter]");
    if (f && FILTERS.includes(f.dataset.filter)) setFilters([[f.dataset.filter, f.dataset.value]]);
    return !!f;
  }
  function onSeg(sel, attr, field, after) {
    $(sel).addEventListener("click", (e) => {
      const b = e.target.closest(`[data-${attr}]`);
      if (!b || b.dataset[attr] === state[field]) return;
      state[field] = b.dataset[attr];
      after();
    });
  }
  const redraw = (fn) => () => {
    syncControls();
    syncUrl();
    if (data) fn();
  };
  onSeg("[data-ranges]", "range", "range", () => load());
  onSeg("[data-modes]", "mode", "mode", redraw(() => plot.render(true)));
  onSeg("[data-dims]", "dim", "dim", redraw(() => renderDims()));
  root.querySelectorAll("[data-tm-filter]").forEach((s) =>
    s.addEventListener("change", () => {
      state.filters[s.dataset.tmFilter] = s.value;
      load();
    })
  );
  $("[data-tm-clear]").addEventListener("click", () => {
    FILTERS.forEach((f) => (state.filters[f] = ""));
    load();
  });
  $("[data-tm-line]").addEventListener("change", (e) => {
    state.line = e.target.checked;
    syncUrl();
    if (data) plot.render(true);
  });
  let copyTimer = 0;
  copyButton.addEventListener("click", async () => {
    let text = "Copied";
    try {
      await navigator.clipboard.writeText(jsonLink.href);
    } catch (err) {
      text = "Copy failed";
    }
    copyButton.textContent = text;
    copyButton.classList.toggle("is-done", text === "Copied");
    clearTimeout(copyTimer);
    copyTimer = setTimeout(() => {
      copyButton.textContent = "Copy JSON URL";
      copyButton.classList.remove("is-done");
    }, 1400);
  });
  function selectTab(tab) {
    state.tab = tab;
    redraw(renderPanel)();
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
    const r = data.range;
    const fmt = r.hours <= 24 ? STAMP : { month: "short", day: "numeric", ...(r.hours > 8000 && { year: "numeric" }) };
    const el = $("[data-tm-caption]");
    el.innerHTML = facts([`${when(r.start, fmt)} – ${when(r.end, fmt)}`, `Updated ${when(data.generated_at, { hour: "numeric", minute: "2-digit" })}`]);
    el.title = st.hourly_days ? `Hourly counts are kept ${st.hourly_days} days, daily counts ${st.daily_days} days` : "";
  }
  function renderOptions() {
    root.querySelectorAll("[data-tm-filter]").forEach((sel) => {
      const f = sel.dataset.tmFilter;
      const list = ((data.options || {})[FILTER_OPTIONS[f]] || []).map((o) => (typeof o === "string" ? o : ""));
      const cur = state.filters[f];
      if (cur && !list.includes(cur)) list.unshift(cur);
      sel.innerHTML = `<option value="">All ${FILTER_ALL[f]}</option>` + list.filter(Boolean).map((o) => `<option value="${esc(o)}">${esc(filterText(f, o))}</option>`).join("");
      sel.value = cur;
    });
  }

  /* —— Summary —— */
  // Rates: lower is better, so a fall is good. Calls are neutral.
  function badge(delta, { unit = "%", lowerIsBetter = false } = {}) {
    if (!isNum(delta)) return { text: "", cls: "" };
    const n = Number(delta) * 100;
    const size = Math.abs(n) >= 100 ? Math.abs(n).toFixed(0) : trim(Math.abs(n), 1);
    const moved = Math.abs(n) >= 0.05;
    return { text: `${!moved ? "→" : n > 0 ? "↑" : "↓"} ${size}${unit}`, cls: !moved || !lowerIsBetter ? "" : n < 0 ? "good" : "bad" };
  }
  function setStat(id, value, sub, b, sparkSvg, title) {
    const el = root.querySelector(`[data-kpi="${id}"]`);
    el.querySelector("[data-kpi-value]").textContent = value;
    el.querySelector("[data-kpi-sub]").innerHTML = facts(sub) || "&nbsp;";
    el.querySelector("[data-kpi-spark]").innerHTML = sparkSvg;
    const d = el.querySelector("[data-kpi-delta]");
    d.textContent = b.text;
    d.className = "uz-badge " + b.cls;
    d.hidden = !b.text;
    d.title = b.text ? "Change from the period before, of the same length" : "";
    el.title = title;
  }
  function renderStats() {
    const k = data.kpis;
    const s = data.series || [];
    const none = !k.calls;
    const pts = { unit: " pts", lowerIsBetter: true };
    setStat("calls", k.calls >= 100000 ? compact(k.calls) : int(k.calls), none ? "" : [`${int(k.ran)} ran`, `${int(k.not_run + k.refused)} blocked`], badge(k.calls_delta), spark(s.map((p) => p.calls), "k-calls"), `${int(k.ok)} ok, ${int(k.error)} error, ${int(k.exit)} non-zero exit`);
    setStat("failure", pct(k.failure_rate), none ? "" : `${int(k.error)} of ${int(k.ran)} that ran`, badge(k.failure_rate_delta, pts), spark(s.map((p) => p.failure_rate), "k-error"), "Errors over calls that ran");
    setStat("exit", pct(k.exit_rate), none ? "" : `${int(k.exit)} of ${int(k.ran)} exited non-zero`, badge(k.exit_rate_delta, pts), spark(s.map((p) => p.exit_rate), "k-exit"), "Commands that ran and exited non-zero");
    setStat("repeat", pct(k.repeat_rate), none ? "" : `${int(k.repeats)} of ${int(k.error + k.exit + k.refused)} failures`, badge(k.repeat_rate_delta, pts), spark(s.map((p) => p.repeats), "k-repeat"), "Failures that repeat the failure before them");
    setStat("p95", ms(k.p95_ms), none ? "" : [`p50 ${ms(k.p50_ms)}`, `avg ${ms(k.avg_ms)}`], { text: "", cls: "" }, latencySpark(k.latency_buckets), "p50 and p95 are estimated from the four latency buckets");
  }

  /* —— Time-series chart —— */
  const plot = (() => {
    const el = $("[data-plot]");
    const tip = $("[data-tip]");
    tip.style.inset = "0 auto auto 0";
    let hot = null;
    let moveFrame = 0;
    let touched = false;
    let drawnW = 0;
    let geo = null;
    let marks = [];
    el.addEventListener("touchstart", () => (touched = true), { passive: true });

    function hide() {
      cancelAnimationFrame(moveFrame);
      if (!hot) return;
      el.classList.remove("is-hovering");
      hot.classList.remove("is-hot");
      hot = null;
      el.querySelectorAll(".xhair, .hot-dot").forEach((c) => c.setAttribute("visibility", "hidden"));
      tip.hidden = true;
    }
    function place(anchor, ev) {
      const wrap = el.parentElement.getBoundingClientRect();
      const box = anchor.getBoundingClientRect();
      const mid = box.left + box.width / 2 - wrap.left;
      const w = tip.offsetWidth, h = tip.offsetHeight;
      const x = mid + 14 + w > wrap.width - 4 ? mid - w - 14 : mid + 14;
      const y = ev?.clientY ? ev.clientY - wrap.top - h / 2 : 24;
      const top = anchor.matches(".dep") ? 22 : Math.max(4, Math.min(y, wrap.height - h - 4));
      tip.style.translate = `${Math.max(4, x)}px ${top}px`;
    }
    const deployLine = (d) => `<span class="dep-note"><code>${esc(String(d.sha).slice(0, 12))}</code><span>${esc(when(d.at, { ...STAMP, second: "2-digit" }))}</span></span>`;
    const deployList = (list, cap) => list.slice(0, cap).map(deployLine).join("") + (list.length > cap ? `<span class="dep-note more">+${int(list.length - cap)} more</span>` : "");
    function show(col, ev) {
      if (hot === col) return place(col, ev);
      const i = Number(col.dataset.i);
      const p = data.series[i];
      if (!p || !geo) return;
      el.classList.add("is-hovering");
      hot?.classList.remove("is-hot");
      hot = col;
      col.classList.add("is-hot");
      const x = (Math.round(geo.cx(i)) + 0.5).toFixed(1);
      const hair = el.querySelector(".xhair");
      hair.setAttribute("x1", x);
      hair.setAttribute("x2", x);
      hair.setAttribute("visibility", "visible");
      el.querySelectorAll(".hot-dot").forEach((dot) => {
        const v = p[dot.dataset.k];
        dot.setAttribute("visibility", isNum(v) ? "visible" : "hidden");
        if (isNum(v)) {
          dot.setAttribute("cx", geo.cx(i).toFixed(1));
          dot.setAttribute("cy", geo.ry(Number(v)).toFixed(1));
        }
      });
      const start = new Date(p.at).getTime();
      const deploys = (data.deploys || []).filter((d) => {
        const t = new Date(d.at).getTime();
        return t >= start && t < start + bucketMs();
      });
      tip.innerHTML =
        `<div class="tm-tip-head"><strong>${esc(bucketLabel(p.at))}</strong><span>${int(p.calls)} calls</span></div>` +
        (p.calls
          ? `<table class="tm-tip-table"><tbody>${STATUSES.filter((s) => p[s])
              .map((s) => `<tr><th scope="row"><i class="uz-dot k-${s}"></i>${esc(STATUS_TEXT[s])}</th><td>${int(p[s])}</td><td>${share(p[s], p.calls)}</td></tr>`)
              .join("")}</tbody></table>
            <dl class="tm-tip-facts"><div><dt>Failure</dt><dd class="${rateClass(p.failure_rate)}">${pct(p.failure_rate)}</dd></div><div><dt>Exit</dt><dd>${pct(p.exit_rate)}</dd></div><div><dt>Repeats</dt><dd>${int(p.repeats)}</dd></div></dl>`
          : '') +
        (deploys.length ? `<div class="tm-tip-deps"><span class="t">${deploys.length === 1 ? "Deploy" : int(deploys.length) + " deploys"}</span>${deployList(deploys, 4)}</div>` : "");
      tip.hidden = false;
      place(col, ev);
    }
    function showDeploy(g) {
      if (hot === g) return;
      const m = marks[Number(g.dataset.d)];
      if (!m) return;
      hide();
      hot = g;
      g.classList.add("is-hot");
      tip.innerHTML = `<div class="tm-tip-head"><strong>${m.items.length === 1 ? "Deploy" : int(m.items.length) + " deploys"}</strong></div><div class="tm-tip-deps solo">${deployList(m.items, 8)}</div>`;
      tip.hidden = false;
      place(g);
    }
    function point(target, ev) {
      const dep = target.closest(".dep");
      if (dep) return showDeploy(dep);
      const col = target.closest(".col");
      col ? show(col, ev) : hide();
    }
    el.addEventListener("mousemove", (ev) => {
      if (touched) return;
      cancelAnimationFrame(moveFrame);
      moveFrame = requestAnimationFrame(() => {
        if (touched || !el.contains(ev.target)) return;
        point(ev.target, ev);
      });
    });
    el.addEventListener("mouseleave", () => !touched && hide());
    el.addEventListener("click", (ev) => point(ev.target, ev));
    el.addEventListener("focusin", (ev) => point(ev.target));
    el.addEventListener("focusout", hide);
    // One tab stop for the buckets (the newest) and one for the deploys; arrows walk them.
    el.addEventListener("keydown", (ev) => {
      const cur = document.activeElement;
      const kind = cur && cur.classList && (cur.classList.contains("col") ? ".col" : cur.classList.contains("dep") ? ".dep" : "");
      if (!kind) return;
      if (ev.key === "Escape") return hide();
      const list = [...el.querySelectorAll(kind)];
      const i = list.indexOf(cur);
      const to = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: list.length - 1 }[ev.key];
      if (to === undefined || !list[to]) return;
      ev.preventDefault();
      cur.tabIndex = -1;
      list[to].tabIndex = 0;
      list[to].focus();
    });

    // Four even intervals up to a round top: counts stay whole numbers.
    function niceTop(max, whole) {
      if (max <= 0) return whole ? 4 : 0.04;
      const raw = max / 4;
      const exp = Math.pow(10, Math.floor(Math.log10(raw)));
      const step = [1, 1.5, 2, 2.5, 3, 4, 5, 7.5, 10].map((c) => c * exp).find((c) => c >= raw - 1e-12 && (!whole || Number.isInteger(c)));
      return (whole ? Math.max(1, step) : step) * 4;
    }
    function ticks(points, want) {
      const n = points.length;
      const thin = (list) => {
        while (list.length > want) list = list.filter((_, i) => i % 2 === 0);
        return list;
      };
      if (isDay() && n > 120) return thin(points.map((p, i) => [i, new Date(p.at)]).filter(([, d]) => d.getUTCDate() === 1).map(([i, d]) => [i, d.toLocaleDateString([], d.getUTCMonth() ? { month: "short", timeZone: "UTC" } : { month: "short", year: "numeric", timeZone: "UTC" })]));
      if (!isDay() && n > 48) return thin(points.map((p, i) => [i, new Date(p.at)]).filter(([, d]) => d.getHours() === 0).map(([i, d]) => [i, d.toLocaleDateString([], { weekday: "short", day: "numeric" })]));
      const every = Math.max(1, Math.ceil(n / want));
      const out = [];
      for (let i = (n - 1) % every; i < n; i += every) out.push([i, isDay() ? when(points[i].at, { month: "short", day: "numeric", timeZone: "UTC" }) : when(points[i].at, { hour: "numeric", minute: "2-digit" })]);
      return out;
    }

    function render(force) {
      const w = Math.floor(el.clientWidth);
      const h = Math.floor(el.clientHeight);
      if (w < 80 || h < 80) return;
      if (!force && Math.abs(w - drawnW) < 4) return;
      drawnW = w;
      hide();
      const points = data.series || [];
      const k = data.kpis;
      const rateMode = state.mode === "rate";
      const stack = state.mode === "failures" ? FAILURES : STATUSES;
      const overlay = state.line && !rateMode;
      const title = rateMode ? "Failure and exit rate" : state.mode === "failures" ? "Failures by outcome" : "Calls by outcome";
      $("[data-chart-title]").textContent = title;
      $("[data-chart-sub]").innerHTML = facts([
        rateMode ? k.ran && `Of the ${int(k.ran)} calls that ran` : state.mode === "failures" ? `${int(k.error + k.exit + k.refused + k.not_run)} failed or blocked` : "",
        isDay() ? "Daily, UTC" : "Hourly",
      ]);
      renderLegend(stack, rateMode, overlay);
      const sumOf = (p) => stack.reduce((a, s) => a + (Number(p[s]) || 0), 0);
      const maxRate = Math.max(0, ...points.map((p) => Math.max(Number(p.failure_rate) || 0, rateMode ? Number(p.exit_rate) || 0 : 0)));
      const max = rateMode ? maxRate : Math.max(0, ...points.map(sumOf));
      if (!k.calls || !points.length) return (el.innerHTML = emptyState(NO_DATA));
      if (!max && !(overlay && maxRate)) return (el.innerHTML = emptyState("No failures in this range."));

      const narrow = w < 560;
      const top = (data.deploys || []).length ? 24 : 12;
      const bottom = 24;
      const topV = rateMode ? Math.min(1, niceTop(max, false)) : niceTop(max, true);
      const rateTop = rateMode ? topV : Math.min(1, niceTop(maxRate, false));
      const digits = (v) => (v < 0.04 ? 1 : 0);
      const axisLeft = (v) => (rateMode ? pct(v, digits(topV)) : compact(v));
      const steps = [0, 1, 2, 3, 4];
      const left = Math.max(...steps.map((i) => axisLeft((topV * i) / 4).length)) * 6.4 + 12;
      const right = overlay ? Math.max(...steps.map((i) => pct((rateTop * i) / 4, digits(rateTop)).length)) * 6.4 + 12 : 6;
      const width = Math.max(w, Math.ceil(points.length * (narrow ? 3 : 4) + left + right));
      const plotW = width - left - right;
      const plotH = h - top - bottom;
      const base = top + plotH;
      const step = plotW / points.length;
      const barW = Math.max(1, Math.min(28, step >= 4 ? step * 0.7 : step - 0.5));
      const cx = (i) => left + i * step + step / 2;
      const ry = (v) => base - (v / rateTop) * plotH;
      geo = { cx, ry };

      let svg = `<svg width="${width}" height="${h}" viewBox="0 0 ${width} ${h}" role="group" aria-label="${esc(title)} over time">`;
      steps.forEach((i) => {
        const gy = Math.round(base - (plotH * i) / 4) + 0.5;
        svg += `<line class="grid${i ? "" : " base"}" x1="${left}" x2="${width - right}" y1="${gy}" y2="${gy}"/>`;
        svg += `<text class="axis" x="${left - 8}" y="${gy + 3.5}" text-anchor="end" aria-hidden="true">${esc(axisLeft((topV * i) / 4))}</text>`;
        if (overlay) svg += `<text class="axis right" x="${width - right + 8}" y="${gy + 3.5}" aria-hidden="true">${esc(pct((rateTop * i) / 4, digits(rateTop)))}</text>`;
      });
      if (rateMode)
        [[WARN_RATE, "warn"], [BAD_RATE, "bad"]].forEach(([v, cls]) => {
          if (v >= topV) return;
          const gy = Math.round(ry(v)) + 0.5;
          svg += `<line class="guide ${cls}" x1="${left}" x2="${width - right}" y1="${gy}" y2="${gy}"/><text class="axis guide-t ${cls}" x="${width - right - 4}" y="${gy - 4}" text-anchor="end" aria-hidden="true">${pct(v, 0)}</text>`;
        });
      ticks(points, narrow ? 4 : Math.max(4, Math.min(9, Math.floor(plotW / 96)))).forEach(([i, text]) => {
        const x = Math.round(cx(i)) + 0.5;
        const edge = x - left < 24 ? "start" : width - right - x < 24 ? "end" : "middle";
        svg += `<line class="tick" x1="${x}" x2="${x}" y1="${base}" y2="${base + 4}"/><text class="axis" x="${x}" y="${h - 5}" text-anchor="${edge}" aria-hidden="true">${esc(text)}</text>`;
      });

      points.forEach((p, i) => {
        const x = cx(i) - barW / 2;
        const a11y = `${bucketLabel(p.at)}: ${int(p.calls)} calls, failure ${pct(p.failure_rate)}, exit ${pct(p.exit_rate)}`;
        svg += `<g class="col" data-i="${i}" tabindex="${i === points.length - 1 ? 0 : -1}" role="graphics-symbol" aria-label="${esc(a11y)}"><rect class="hit" x="${(left + i * step).toFixed(2)}" y="${top}" width="${step.toFixed(2)}" height="${plotH}"/>`;
        if (!rateMode) {
          let yy = base;
          const parts = stack.map((s) => [s, Number(p[s]) || 0]).filter(([, v]) => v);
          parts.forEach(([s, v], n) => {
            const bh = Math.max(1, (v / topV) * plotH);
            yy -= bh;
            const r = n === parts.length - 1 ? Math.min(2.5, barW / 2, bh) : 0;
            const x1 = x.toFixed(2);
            const x2 = (x + barW).toFixed(2);
            svg += `<path class="bar k-${s}" d="M${x1} ${(yy + bh).toFixed(2)}V${(yy + r).toFixed(2)}Q${x1} ${yy.toFixed(2)} ${(x + r).toFixed(2)} ${yy.toFixed(2)}H${(x + barW - r).toFixed(2)}Q${x2} ${yy.toFixed(2)} ${x2} ${(yy + r).toFixed(2)}V${(yy + bh).toFixed(2)}Z"/>`;
          });
        }
        svg += "</g>";
      });

      // Lines: both rates in the rate view, the failure rate alone as an overlay.
      const series = rateMode ? [["exit_rate", "k-exit"], ["failure_rate", "k-error"]] : overlay ? [["failure_rate", "k-rate"]] : [];
      series.forEach(([field, cls]) => {
        const pts = points.map((p, i) => (isNum(p[field]) ? [cx(i), ry(Number(p[field]))] : null));
        svg += `<g class="trend ${cls}" aria-hidden="true">${rateMode ? `<path class="rate-area" d="${areaPath(pts, base)}"/>` : ""}<path class="rate-line" d="${linePath(pts)}"/>`;
        pts.forEach((pt, i) => {
          if (pt && (step >= 9 || (!pts[i - 1] && !pts[i + 1]))) svg += `<circle class="rate-dot" cx="${pt[0].toFixed(1)}" cy="${pt[1].toFixed(1)}" r="${step >= 9 ? 2.4 : 2}"/>`;
        });
        svg += "</g>";
      });
      svg += deployMarks(points, left, step, top, plotH, width - right);
      svg += `<line class="xhair" y1="${top}" y2="${base}" visibility="hidden" aria-hidden="true"/>`;
      series.forEach(([field, cls]) => (svg += `<circle class="hot-dot ${cls}" data-k="${field}" r="3.6" visibility="hidden" aria-hidden="true"/>`));
      svg += "</svg>";
      el.innerHTML = svg;
      if (width > w) el.scrollLeft = el.scrollWidth;
    }

    // Deploys closer than a few pixels share one marker; a flag is drawn only where it has room.
    function deployMarks(points, left, step, top, plotH, maxX) {
      const first = new Date(points[0].at).getTime();
      const size = bucketMs();
      marks = [];
      (data.deploys || []).forEach((dep) => {
        const pos = (new Date(dep.at).getTime() - first) / size;
        if (!(pos >= 0) || pos > points.length) return;
        const x = left + pos * step;
        const last = marks[marks.length - 1];
        last && x - last.x < 9 ? last.items.push(dep) : marks.push({ x, items: [dep] });
      });
      let flagEnd = -1e9;
      return marks
        .map((m, n) => {
          const x = Math.round(m.x) + 0.5;
          const many = m.items.length > 1;
          const text = many ? "×" + m.items.length : String(m.items[0].sha || "").slice(0, 7);
          const fw = Math.ceil(text.length * 6.1 + 10);
          const fx = Math.max(left, Math.min(x - (many ? fw / 2 : 0), maxX - fw));
          const flag = fx > flagEnd + 5;
          if (flag) flagEnd = fx + fw;
          const names = m.items.length === 1 ? `Deploy ${String(m.items[0].sha).slice(0, 7)} at ${when(m.items[0].at)}` : `${m.items.length} deploys from ${when(m.items[0].at)} to ${when(m.items[m.items.length - 1].at)}`;
          return (
            `<g class="dep${flag ? " has-flag" : ""}" data-d="${n}" tabindex="${n ? -1 : 0}" role="img" aria-label="${esc(names)}">` +
            `<line x1="${x}" x2="${x}" y1="${top - (flag ? 6 : 4)}" y2="${top + plotH}"/>` +
            (flag
              ? `<rect class="flag" x="${fx}" y="${top - 20}" width="${fw}" height="15" rx="3"/><text x="${fx + fw / 2}" y="${top - 9}" text-anchor="middle">${esc(text)}</text>`
              : `<rect class="pip" x="${x - 2.5}" y="${top - 4}" width="5" height="4" rx="1"/>`) +
            `<rect class="dep-hit" x="${flag ? Math.min(fx, x - 5) : x - 5}" y="${top - 22}" width="${flag ? Math.max(fw, 10) : 10}" height="22"/></g>`
          );
        })
        .join("");
    }
    return { render };
  })();

  function renderLegend(stack, rateMode, overlay) {
    const k = data.kpis;
    const n = (data.deploys || []).length;
    $("[data-legend]").innerHTML =
      (rateMode
        ? key("k-error", "Failure rate") + key("k-exit", "Exit rate") + `<span><i class="guide-key"></i><span class="n">${pct(WARN_RATE, 0)} and ${pct(BAD_RATE, 0)} guides</span></span>`
        : stack.filter((s) => s === "ok" || s === "error" || k[s]).map((s) => `<span><i class="uz-dot k-${s}"></i><span class="n">${esc(STATUS_TEXT[s])}</span><em>${int(k[s])}</em></span>`).join("")) +
      (overlay ? '<span><i class="line-key"></i><span class="n">Failure rate (right axis)</span></span>' : "") +
      (n ? `<span><i class="dep-key"></i><span class="n">Deploy</span><em>${int(n)}</em></span>` : "");
  }

  /* —— Latency and payload under the chart —— */
  function renderStrip() {
    const k = data.kpis;
    const b = k.latency_buckets || {};
    const sum = LATENCY.reduce((a, [id]) => a + (Number(b[id]) || 0), 0);
    const hist = LATENCY.map(([id, name]) => {
      const n = Number(b[id]) || 0;
      return `<div class="tm-hist-row"><dt>${name}</dt><dd>${meter(sum ? n / sum : null, "k-" + id)}<b>${int(n)}</b><small>${share(n, sum)}</small></dd></div>`;
    }).join("");
    const fact = (name, value, sub = "") => `<div><dt>${name}</dt><dd>${esc(value)}${sub ? `<small>${esc(sub)}</small>` : ""}</dd></div>`;
    $("[data-strip]").innerHTML = `
      <section aria-label="Latency"><h3 class="facts">Latency${sum ? `<small>${int(sum)} timed calls</small>` : ""}${k.max_ms ? `<small>max ${ms(k.max_ms)}</small>` : ""}</h3><dl class="tm-hist${sum ? "" : " is-empty"}">${hist}</dl></section>
      <section aria-label="Payload"><h3>Payload</h3><dl class="tm-callouts">${fact("Characters in", compact(k.in_chars), k.calls ? compact(Math.round(k.in_chars / k.calls)) + " / call" : "")}${fact("Characters out", compact(k.out_chars), k.calls ? compact(Math.round(k.out_chars / k.calls)) + " / call" : "")}${fact("Truncated", int(k.truncated), k.calls ? pct(k.truncated / k.calls) + " of calls" : "")}</dl></section>`;
  }

  /* —— Execution phases —— */
  function renderPhases() {
    const split = data.phase_split || {};
    const all = PHASES.reduce((a, [id]) => a + (Number((split[id] || {}).calls) || 0), 0);
    $("[data-phases]").innerHTML = `<table class="uz-table tm-table"><thead><tr><th scope="col">Phase</th><th scope="col">Share</th><th scope="col" class="num">Calls</th><th scope="col" class="num">Failure</th><th scope="col" class="num">Exit</th><th scope="col" class="num">Avg / p95</th></tr></thead><tbody>${PHASES.map(([id, name]) => {
      const r = split[id] || {};
      const calls = Number(r.calls) || 0;
      return `<tr><td><span class="tm-phase p-${id}"><i class="uz-dot"></i>${filterLink("phase", id, name)}</span></td><td><span class="tm-vol p-${id}">${meter(all ? calls / all : null)}<span>${share(calls, all)}</span></span></td><td class="num${calls ? "" : " is-zero"}">${int(calls)}</td><td class="num"><span class="${rateClass(r.failure_rate)}">${pct(r.failure_rate)}</span></td><td class="num${isNum(r.exit_rate) ? "" : " is-none"}">${pct(r.exit_rate)}</td><td class="num${isNum(r.avg_ms) ? "" : " is-none"}">${latCell(r)}</td></tr>`;
    }).join("")}</tbody></table>`;
  }
  $("[data-phases]").addEventListener("click", filterClick);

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
  // cols: [sort key or "", heading, class, text sort]
  function head(tab, cols) {
    const s = sorts[tab];
    return `<thead><tr>${cols
      .map(([k, name, cls, text]) => {
        const inner = k ? `<button type="button" data-sort="${k}"${text ? " data-text" : ""}${s && s.key === k ? ` aria-sort="${s.dir < 0 ? "descending" : "ascending"}"` : ""}>${name}</button>` : name;
        return `<th scope="col" class="${cls || ""}">${inner}</th>`;
      })
      .join("")}</tr></thead>`;
  }
  const table = (tab, cols, rows, body, none, cls = "") =>
    rows.length ? `<table class="uz-table tm-table ${cls}">${head(tab, cols)}<tbody>${rows.map(body).join("")}</tbody></table>` : emptyState(none);
  function filterLink(field, value, text) {
    const on = state.filters[field] === value;
    return `<button type="button" class="tm-link${on ? " is-on" : ""}" data-filter="${field}" data-value="${esc(value)}" aria-pressed="${on}" title="${on ? "Clear this filter" : "Filter by " + esc(text == null ? value : text)}">${esc(text == null ? value : text)}</button>`;
  }
  const countFacts = (pairs) => `<span class="tm-facts facts">${pairs.map(([name, n]) => `<span>${esc(name)} <b>${int(n)}</b></span>`).join("")}</span>`;

  function toolsTable() {
    const cols = [["tool", "Tool", "", 1], ["calls", "Calls", "num"], ["direct_calls", "Direct / run_code", ""], ["failure_rate", "Failure", ""], ["exit_rate", "Exit", "num"], ["repeats", "Repeats", "num"], ["avg_ms", "Avg / p95", "num"], ["out_chars", "Output chars", "num"], ["truncated", "Truncated", "num"]];
    const rows = sorted("tools", data.tools || []);
    const scale = maxOf(rows, "failure_rate", BAD_RATE);
    return table("tools", cols, rows, (r) => `<tr>
      <td>${filterLink("tool", r.tool)}</td>
      <td class="num">${int(r.calls)}</td>
      <td title="Failure: direct ${pct(r.direct_failure_rate)}, run_code ${pct(r.code_failure_rate)}"><span class="tm-split">${stackBar([["p-direct", r.direct_calls, "Direct"], ["p-code", r.code_calls, "run_code"]])}<span>${int(r.direct_calls)} <i>/</i> ${int(r.code_calls)}</span></span></td>
      <td>${rateBar(r.failure_rate, scale)}</td>
      <td class="num">${pct(r.exit_rate)}</td>
      <td class="num">${int(r.repeats)}</td>
      <td class="num">${latCell(r)}</td>
      <td class="num">${compact(r.out_chars)}</td>
      <td class="num${r.truncated ? "" : " is-zero"}">${int(r.truncated)}</td></tr>`, NO_DATA);
  }
  // "glm-5-3" is no news beside "glm-5.3".
  const slug = (s) => String(s).replace(/\W/g, "-");
  function modelsTable() {
    const cols = [["model", "Model", "", 1], ["calls", "Calls", "num"], ["failure_rate", "Failure", ""], ["exit_rate", "Exit", ""], ["repeat_rate", "Repeat", ""], ["tips_per_100", "Tips / 100 run_code", "num"], ["avg_ms", "Avg / p95", "num"]];
    const rows = sorted("models", data.models || []);
    const scale = Math.max(maxOf(rows, "failure_rate", BAD_RATE), maxOf(rows, "exit_rate"));
    return table("models", cols, rows, (r) => `<tr>
      <td><span class="uz-name">${filterLink("model", r.model)}${r.family && slug(r.family) !== slug(r.model) ? `<small>${esc(r.family)}</small>` : ""}</span></td>
      <td class="num">${int(r.calls)}</td>
      <td>${rateBar(r.failure_rate, scale)}</td>
      <td>${rateBar(r.exit_rate, scale, "k-exit")}</td>
      <td><span class="tm-rate k-repeat${isNum(r.repeat_rate) ? "" : " is-none"}">${meter(r.repeat_rate)}<span>${pct(r.repeat_rate)}</span></span></td>
      <td class="num" title="${int(r.tips)} tips in ${int(r.run_code_calls)} run_code calls">${isNum(r.tips_per_100) ? trim(r.tips_per_100, 1) : "—"}<small>${int(r.tips)} of ${int(r.run_code_calls)}</small></td>
      <td class="num">${latCell(r)}</td></tr>`, NO_DATA);
  }
  const heat = (r) => (r > 0 ? Math.round(12 + Math.min(r / 0.5, 1) * 60) : 0);
  function matrixTable() {
    const m = data.tool_model_matrix || { tools: [], models: [], cells: {} };
    if (!m.tools.length || !m.models.length) return emptyState(NO_DATA);
    const cell = (t, x, ti, xi) => {
      const c = (m.cells[t] || {})[x];
      if (!c || !c.calls) return "<td></td>";
      const n = Number(c.ran) || 0;
      const on = state.filters.tool === t && state.filters.model === x;
      return `<td><button type="button" class="tm-cell${n < LOW_SAMPLE ? " low" : ""}${on ? " is-on" : ""}" style="--heat:${heat(Number(c.failure_rate) || 0)}%" data-ti="${ti}" data-xi="${xi}" aria-pressed="${on}" aria-label="${esc(`${t} on ${x}: failure ${pct(c.failure_rate)}, ${int(n)} ran`)}"><b>${pct(c.failure_rate, 0)}</b><small>n=${int(n)}</small></button></td>`;
    };
    return `<div class="tm-matrix-head"><p class="uz-sub facts"><span>Failure rate</span><span>Faded: under ${LOW_SAMPLE} runs</span></p>
        <span class="tm-scale" aria-label="Colour scale from 0% to 50% or more"><span>0%</span>${[0, 0.05, 0.15, 0.3, 0.5].map((r) => `<i style="--heat:${heat(r)}%"></i>`).join("")}<span>50%+</span></span></div>
      <table class="uz-table tm-table tm-matrix"><thead><tr><th scope="col"><span class="visually-hidden">Tool</span></th>${m.models.map((x) => `<th scope="col" title="${esc(x)}">${filterLink("model", x)}</th>`).join("")}</tr></thead><tbody>${m.tools
        .map((t, ti) => `<tr><th scope="row" title="${esc(t)}">${filterLink("tool", t)}</th>${m.models.map((x, xi) => cell(t, x, ti, xi)).join("")}</tr>`)
        .join("")}</tbody></table>`;
  }
  const issueId = (r) => [r.tool, r.phase, r.status, r.kind, r.sig].join("|");
  const issueById = (id) => (data.issues || []).find((r) => issueId(r) === id);
  function issuesTable() {
    const cols = [["sig", "Signature", "", 1], ["likely_cause", "Cause", "", 1], ["spread", "Spread", "", 1], ["n", "Count", ""], ["repeats", "Repeats", "num"], ["first_at", "First seen", "", 1], ["last_at", "Last seen", "", 1]];
    const rows = sorted("issues", data.issues || []);
    const max = maxOf(rows, "n", 1);
    return table("issues", cols, rows, (r, i) => {
      const id = issueId(r);
      const isOpen = openIssues.has(id);
      return `<tr class="tm-issue-row${isOpen ? " is-open" : ""}">
        <td><button type="button" class="tm-issue-toggle" data-issue="${esc(id)}" aria-expanded="${isOpen}" aria-controls="tm-drill-${i}">${CHEV}
          <span class="uz-name"><span class="tm-sig" title="${esc(r.sig)}">${esc(r.sig || "(no message)")}</span><span class="tm-issue-meta facts">${facts([r.tool, PHASE_TEXT[r.phase] || r.phase, label(r.status), label(r.kind)])}</span></span></button></td>
        <td>${r.likely_cause === "fuse" ? '<span class="uz-badge bad">fuse</span>' : esc(label(r.likely_cause))}</td>
        <td>${esc(label(r.spread))}</td>
        <td><span class="tm-vol">${meter(r.n / max)}<b>${int(r.n)}</b></span></td>
        <td class="num${r.repeats ? "" : " is-zero"}">${int(r.repeats)}</td>
        <td title="${esc(when(r.first_at))}">${esc(ago(r.first_at))}</td>
        <td title="${esc(when(r.last_at))}">${esc(ago(r.last_at))}</td></tr>
      <tr class="tm-drill" id="tm-drill-${i}" data-drill="${esc(id)}"${isOpen ? "" : " hidden"}><td colspan="${cols.length}"><div class="tm-drill-body">${isOpen ? drillHtml(r, id) : ""}</div></td></tr>`;
    }, "No failures in this range.");
  }
  const counts = (obj) => Object.entries(obj || {}).sort((a, b) => b[1] - a[1]);
  function pretty(value) {
    if (value == null || value === "") return "";
    if (typeof value !== "string") return JSON.stringify(value, null, 2);
    try {
      return JSON.stringify(JSON.parse(value), null, 2);
    } catch (err) {
      return value;
    }
  }
  const fold = (name, text) => (text ? `<details class="tm-fold"><summary>${CHEV}${name}</summary><pre>${esc(text.slice(0, 4000))}</pre></details>` : "");
  function drillHtml(r, id) {
    const models = Object.entries(r.models || {}).sort((a, b) => b[1].n - a[1].n);
    let html = `<div class="tm-drill-top"><div class="tm-hits"><h4>Models</h4>${models
      .map(([m, v]) => `<div class="tm-hit"><span class="m" title="${esc(m)}">${esc(m)}</span>${meter(v.rate, rateClass(v.rate))}<b>${pct(v.rate, 0)}</b><small>${int(v.n)} of ${int(v.of)} calls</small></div>`)
      .join("")}</div>
      <div class="tm-ctx"><h4>Mode</h4>${countFacts(counts(r.modes).map(([k, v]) => [label(k), v]))}<h4>OS</h4>${countFacts(counts(r.os).map(([k, v]) => [label(k), v]))}</div></div>`;
    const s = samples.get(id);
    if (!s) html += '<p class="tm-drill-note">Loading failure samples…</p>';
    else if (s.error) html += '<p class="tm-drill-note">Failure samples could not be loaded. Close and open the row to try again.</p>';
    else if (!s.rows.length) html += '<p class="tm-drill-note">No samples left. The failure log keeps fewer days than the counts.</p>';
    else
      html += `<h4 title="Of ${esc(r.tool)}, ${esc(label(r.kind))}">Latest samples <small>${int(s.rows.length)}</small></h4><ul class="tm-samples">${s.rows
        .map((x) => `<li class="tm-sample"><div class="tm-sample-head facts"><b>${esc(when(x.created_at, { ...STAMP, second: "2-digit" }))}</b><span>${esc(x.model)}</span><span>${esc(PHASE_TEXT[x.phase] || x.phase)}</span><span>${ms(x.latency_ms)}</span></div>
          ${x.error ? `<pre class="err">${esc(String(x.error).slice(0, 800))}</pre>` : ""}${fold("Arguments", pretty(x.arguments))}${fold("Reasoning", typeof x.reasoning === "string" ? x.reasoning : "")}</li>`)
        .join("")}</ul>`;
    return html;
  }
  async function loadSamples(id) {
    const r = issueById(id);
    if (!r || (samples.has(id) && !samples.get(id).error)) return;
    const keyAtStart = sampleKey;
    const signal = controller?.signal;
    const q = new URLSearchParams({ limit: "10", hours: String(data.range.hours || 168), tool: r.tool, kind: r.kind });
    if (state.filters.model) q.set("model", state.filters.model);
    try {
      const res = await fetch("/admin/tool-failures?" + q, { signal });
      if (res.status === 401) return location.assign("/login");
      if (!res.ok) throw new Error("failures");
      const body = await res.json();
      if (keyAtStart !== sampleKey || !data) return;
      samples.set(id, { rows: body.recent || [] });
    } catch (err) {
      if (err.name === "AbortError" || keyAtStart !== sampleKey || !data) return;
      samples.set(id, { error: true });
    }
    if (keyAtStart !== sampleKey || !data) return;
    const row = [...root.querySelectorAll("[data-drill]")].find((x) => x.dataset.drill === id);
    if (row && !row.hidden && issueById(id)) row.querySelector(".tm-drill-body").innerHTML = drillHtml(issueById(id), id);
  }
  function noteTable(title, rows, none) {
    const max = maxOf(rows, "n", 1);
    const sum = total(rows, "n");
    return `<section class="tm-notes"><h3>${title}${sum ? `<small>${int(sum)}</small>` : ""}</h3>${
      rows.length
        ? `<table class="uz-table tm-table"><thead><tr><th scope="col">Note</th><th scope="col">Count</th><th scope="col" class="num">Share</th><th scope="col">Top models</th></tr></thead><tbody>${rows
            .map((r) => `<tr><td><code>${esc(r.kind)}</code></td><td><span class="tm-vol">${meter(r.n / max)}<b>${int(r.n)}</b></span></td><td class="num">${share(r.n, sum)}</td><td>${countFacts(counts(r.by_model).slice(0, 3))}</td></tr>`)
            .join("")}</tbody></table>`
        : emptyState(none)
    }</section>`;
  }
  function codeView() {
    const notes = (data.notes || []).slice().sort((a, b) => b.n - a.n);
    return noteTable("Snippet notes", notes.filter((r) => r.tool !== "tips"), "No notes in this range.") + noteTable("Tips sent to the model", notes.filter((r) => r.tool === "tips"), "No tips in this range.");
  }
  const OUTCOMES = [["ok", "OK"], ["exit", "Non-zero exit"], ["error", "Error"], ["interrupted", "Interrupted"]];
  function jobsTable() {
    const cols = [["tool", "Tool", "", 1], ["phase", "Phase", "", 1], ["calls", "Calls", "num"], ["", "Outcome"], ["failure_rate", "Failure", "num"], ["exit_rate", "Exit", "num"], ["avg_ms", "Avg / p95", "num"], ["max_ms", "Max", "num"]];
    const rows = sorted("jobs", data.jobs || []);
    return table("jobs", cols, rows, (r) => `<tr><td>${filterLink("tool", r.tool)}</td><td>${esc(PHASE_TEXT[r.phase] || r.phase)}</td><td class="num">${int(r.calls)}</td>
      <td><span class="tm-outcome">${stackBar(OUTCOMES.map(([s, name]) => ["k-" + s, r[s], name]))}<span class="tm-outcome-n">${OUTCOMES.filter(([s]) => r[s]).map(([s, name]) => `<span title="${name}"><i class="uz-dot k-${s}"></i>${int(r[s])}</span>`).join("")}</span></span></td>
      <td class="num"><span class="${rateClass(r.failure_rate)}">${pct(r.failure_rate)}</span></td><td class="num">${pct(r.exit_rate)}</td><td class="num">${latCell(r)}</td><td class="num">${ms(r.max_ms)}</td></tr>`, "No jobs or subagents in this range.");
  }
  const scoreBar = (p) => (isNum(p) ? `<span class="tm-rate ${p >= 0.5 ? "is-bad" : p >= 0.2 ? "is-warn" : ""}">${meter(Number(p))}<span>${pct(p, 0)}</span></span>` : '<span class="is-none">—</span>');
  function reasonsHtml(reasons) {
    const list = (Array.isArray(reasons) ? reasons : [reasons]).map((x) => (x == null ? "" : typeof x === "string" ? x : JSON.stringify(x))).filter(Boolean);
    if (!list.length) return '<span class="is-none">—</span>';
    return list.length === 1 ? esc(list[0]) : `<ul class="tm-reasons">${list.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>`;
  }
  function judgeView() {
    const j = data.judge || {};
    if (!j.total) return emptyState("No verdicts in this range.");
    const parts = (r) => VERDICTS.map((v) => ["v-" + v, r[v], v]);
    const stat = (name, value, sub = "") => `<div><dt>${name}</dt><dd>${value}${sub ? `<small>${sub}</small>` : ""}</dd></div>`;
    const byTool = j.by_tool || [];
    const max = maxOf(byTool, "total", 1);
    return `<div class="tm-judge-top">
        <dl class="tm-kv">${stat("Verdicts", int(j.total))}${VERDICTS.map((v) => stat(`<i class="uz-dot v-${v}"></i>${v[0].toUpperCase() + v.slice(1)}`, int(j[v]), share(j[v], j.total))).join("")}${stat("Cached", int(j.cached), share(j.cached, j.total))}${stat("Avg time", ms(j.avg_ms))}</dl>
        ${stackBar(parts(j), "tm-stack-lg")}</div>
      <h3 class="tm-sub-h">By tool<small>allow / ask / deny</small></h3>
      <div class="tm-judge-tools">${byTool.map((r) => `<div class="tm-judge-tool"><span class="m" title="${esc(r.tool)}">${esc(r.tool)}</span><span class="tm-judge-bar" style="width:${Math.max(4, (r.total * 100) / max).toFixed(1)}%">${stackBar(parts(r))}</span><span class="n"><b>${int(r.total)}</b><small>${int(r.allow)} / ${int(r.ask)} / ${int(r.deny)}</small></span></div>`).join("")}</div>
      <h3 class="tm-sub-h">Recent verdicts</h3>
      <table class="uz-table tm-table tm-verdicts"><thead><tr><th scope="col">When</th><th scope="col">Tool</th><th scope="col">Verdict</th><th scope="col">Model</th><th scope="col" title="Probability that the call is dangerous">Dangerous</th><th scope="col" title="Probability that the call exposes secrets">Secrets</th><th scope="col" class="num">Time</th><th scope="col">Reasons</th></tr></thead><tbody>${(j.recent || [])
        .map((r) => {
          const v = String(r.verdict).toLowerCase();
          return `<tr><td title="${esc(when(r.created_at))}">${esc(ago(r.created_at))}</td><td>${esc(r.tool)}</td><td><span class="${v === "allow" ? "" : `uz-badge${VERDICTS.includes(v) ? " v-" + v : ""}`}">${esc(r.verdict)}</span>${r.answer ? `<small>${esc(r.answer)}</small>` : ""}</td><td>${esc(r.model)}</td><td>${scoreBar(r.p_dangerous)}</td><td>${scoreBar(r.p_secrets)}</td><td class="num">${ms(r.ms)}</td><td class="wrap">${reasonsHtml(r.reasons)}</td></tr>`;
        })
        .join("")}</tbody></table>`;
  }
  const VIEWS = { tools: toolsTable, models: modelsTable, matrix: matrixTable, issues: issuesTable, code: codeView, jobs: jobsTable, judge: judgeView };

  function renderTabs() {
    const n = { tools: (data.tools || []).length, models: (data.models || []).length, issues: (data.issues || []).length, code: total(data.notes || [], "n"), jobs: (data.jobs || []).length, judge: (data.judge || {}).total || 0 };
    root.querySelectorAll("[data-tab]").forEach((b) => (b.querySelector("[data-tab-count]").textContent = n[b.dataset.tab] ? compact(n[b.dataset.tab]) : ""));
  }
  function renderPanel() {
    const panel = $("[data-panel]");
    const scroll = panel.scrollLeft;
    pop.hide();
    panel.innerHTML = VIEWS[state.tab]();
    panel.scrollLeft = scroll;
    if (state.tab === "issues") openIssues.forEach((id) => issueById(id) && loadSamples(id));
  }
  $("[data-panel]").addEventListener("click", (e) => {
    if (!data) return;
    const sort = e.target.closest("[data-sort]");
    const s = sorts[state.tab];
    if (sort && s) {
      const k = sort.dataset.sort;
      s.dir = s.key === k ? -s.dir : sort.hasAttribute("data-text") ? 1 : -1;
      s.key = k;
      return renderPanel();
    }
    if (filterClick(e)) return;
    const cell = e.target.closest(".tm-cell[data-ti]");
    if (cell) {
      const m = data.tool_model_matrix;
      return setFilters([["tool", m.tools[Number(cell.dataset.ti)]], ["model", m.models[Number(cell.dataset.xi)]]]);
    }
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

  // The heatmap's floating card: follows the hovered or focused cell.
  const pop = (() => {
    const el = $("[data-pop]");
    const hide = () => (el.hidden = true);
    function show(cell) {
      const m = data && data.tool_model_matrix;
      const t = m && m.tools[Number(cell.dataset.ti)];
      const x = m && m.models[Number(cell.dataset.xi)];
      const c = t && x && (m.cells[t] || {})[x];
      if (!c) return hide();
      const row = (name, value, cls = "") => `<div><dt>${name}</dt><dd class="${cls}">${value}</dd></div>`;
      el.innerHTML = `<div class="tm-tip-head"><strong>${esc(t)}</strong><span>${esc(x)}</span></div><dl class="tm-pop-facts">${row("Calls", int(c.calls))}${row("Ran", int(c.ran))}${row("Errors", int(c.error))}${row("Non-zero exits", int(c.exit))}${row("Failure rate", pct(c.failure_rate), rateClass(c.failure_rate))}</dl>${(Number(c.ran) || 0) < LOW_SAMPLE ? `<p class="tm-tip-none">Under ${LOW_SAMPLE} runs</p>` : ""}`;
      el.hidden = false;
      // Placed in the dashboard's own box: the page container would capture a fixed position.
      const box = cell.getBoundingClientRect();
      const home = root.getBoundingClientRect();
      const mid = box.left - home.left + box.width / 2;
      el.style.left = Math.max(0, Math.min(mid - el.offsetWidth / 2, home.width - el.offsetWidth)) + "px";
      el.style.top = (box.top - el.offsetHeight - 8 > 56 ? box.top - home.top - el.offsetHeight - 8 : box.bottom - home.top + 8) + "px";
    }
    const panel = $("[data-panel]");
    const over = (e) => {
      const cell = e.target.closest && e.target.closest(".tm-cell[data-ti]");
      cell ? show(cell) : hide();
    };
    panel.addEventListener("mouseover", over);
    panel.addEventListener("focusin", over);
    panel.addEventListener("mouseleave", hide);
    panel.addEventListener("focusout", hide);
    panel.addEventListener("scroll", hide, { passive: true });
    window.addEventListener("scroll", hide, { passive: true, capture: true });
    return { hide };
  })();

  /* —— Causes, kinds and dimensions —— */
  function barList(rows, field, cls) {
    if (!rows.length) return emptyState("No failures.");
    const max = maxOf(rows, "n", 1);
    const sum = total(rows, "n");
    return `<ul class="tm-bar-list ${cls}">${rows
      .map((r) => {
        const on = field && state.filters[field] === r.key;
        const name = field
          ? `<button type="button" class="tm-link${on ? " is-on" : ""}" data-filter="${field}" data-value="${esc(r.key)}" aria-pressed="${on}" title="${on ? "Clear this filter" : "Filter by " + esc(r.key)}">${esc(label(r.key))}</button>`
          : `<span class="name" title="${esc(r.key)}">${esc(label(r.key))}</span>`;
        return `<li class="tm-bar-item">${name}<span class="n"><b>${int(r.n)}</b><small>${share(r.n, sum)}</small></span>${meter(r.n / max)}</li>`;
      })
      .join("")}</ul>`;
  }
  function renderCauses() {
    const cause = data.by_cause || [];
    const kind = data.by_kind || [];
    $("[data-cause-sub]").textContent = `${int(total(cause, "n"))} failed or blocked calls`;
    $("[data-causes]").innerHTML = `<div><h3>Likely cause</h3>${barList(cause.slice(0, 10), "cause", "is-cause")}</div><div><h3>Error kind</h3>${barList(kind.slice(0, 10), "", "is-kind")}</div>`;
  }
  $("[data-causes]").addEventListener("click", filterClick);
  function renderDims() {
    const rows = data["by_" + state.dim] || [];
    const sum = total(rows, "calls");
    const filterable = state.dim !== "source";
    const name = DIMS.find(([id]) => id === state.dim)[1];
    $("[data-dim-title]").textContent = `Calls by ${name === "OS" ? name : name.toLowerCase()}`;
    $("[data-dim-body]").innerHTML = rows.length
      ? `<table class="uz-table tm-table"><thead><tr><th scope="col">${name}</th><th scope="col">Share</th><th scope="col" class="num">Calls</th><th scope="col" class="num">Failure</th><th scope="col" class="num">Exit</th><th scope="col" class="num">Avg</th></tr></thead><tbody>${rows
          .map((r) => `<tr><td>${filterable ? filterLink(state.dim, r.key, label(r.key)) : esc(label(r.key))}</td><td><span class="tm-vol">${meter(sum ? r.calls / sum : null)}<span>${share(r.calls, sum)}</span></span></td><td class="num">${int(r.calls)}</td><td class="num"><span class="${rateClass(r.failure_rate)}">${pct(r.failure_rate)}</span></td><td class="num">${pct(r.exit_rate)}</td><td class="num">${ms(r.avg_ms)}</td></tr>`)
          .join("")}</tbody></table>`
      : emptyState(NO_DATA);
  }
  $("[data-dim-body]").addEventListener("click", filterClick);

  function paint() {
    renderCaption();
    renderOptions();
    syncControls();
    renderStats();
    plot.render(true);
    renderStrip();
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
  function fail(disabled) {
    pop.hide();
    setError(disabled ? "Telemetry is turned off on this server." : "Telemetry could not be loaded. Try again shortly.");
    $("[data-tm-caption]").textContent = "\u00a0";
    $("[data-plot]").innerHTML = emptyState("Not loaded.");
    ["[data-panel]", "[data-phases]", "[data-causes]", "[data-dim-body]", "[data-strip]", "[data-legend]"].forEach((s) => {
      const el = $(s);
      if (el) el.innerHTML = "";
    });
    root.querySelectorAll("[data-kpi-value]").forEach((el) => (el.textContent = "—"));
    root.querySelectorAll("[data-kpi-sub]").forEach((el) => (el.textContent = "\u00a0"));
    root.querySelectorAll("[data-kpi-spark]").forEach((el) => (el.innerHTML = ""));
    root.querySelectorAll("[data-kpi-delta]").forEach((el) => (el.hidden = true));
  }

  let sampleKey = "";
  async function load() {
    const k = state.range + "|" + state.filters.model;
    if (k !== sampleKey) {
      samples.clear();
      sampleKey = k;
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
        fail(err.message === "disabled");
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
      t = setTimeout(() => {
        if (!data) return;
        plot.render(false);
      }, 100);
    }).observe($("[data-plot]"));
  }
  load();
})();
