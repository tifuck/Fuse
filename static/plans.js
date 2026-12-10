/* Plans page: fetches /plans.json and paints what each subscription account
   is worth at API prices: the summary, value per dollar by tier, tier
   ladders, one card per account (its owner edits the plan there) and, for
   the account opened, its quota history, Fuse usage and the provider's own
   figures beside Fuse's (/plans/account/<id>). Built on the Usage page's
   .uz pieces. Relies on escapeText() and csrfToken() from app.js. */
(() => {
  const root = document.querySelector("[data-plans]");
  if (!root) return;

  const $ = (sel) => root.querySelector(sel);
  const esc = (s) => escapeText(s == null ? "" : String(s));
  const compactFmt = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
  const intFmt = new Intl.NumberFormat();
  const moneyFmt = new Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  // The Usage page's order, so a provider keeps its colour on both pages.
  const PROVIDER_ORDER = ["zai", "claude", "antigravity", "grok", "chatgpt", "openrouter", "mimo", "kimi", "llama", "devin", "cursor", "ollama", "explabs", "nanogpt", "refuseless", "openai"];
  const PALETTE = ["--uz-s1", "--uz-s2", "--uz-s3", "--uz-s4", "--uz-s5", "--uz-s6", "--uz-s7", "--uz-s8", "--uz-s9", "--uz-s10"];
  const WINDOW_COLORS = ["--uz-s1", "--uz-s3", "--uz-s6", "--uz-s5", "--uz-s7", "--uz-s8"];
  const RANGES = [7, 30, 90, 180];
  // The window an account's history follows (app/plan_usage/views.py _LADDER_KEYS).
  const HISTORY_KEYS = ["7d", "5h", "30d", "plan"];
  // Window lengths plans can be compared on, shortest first.
  const VIEW_ORDER = ["5h", "1d", "7d", "30d", "plan"];
  const METRICS = [["requests", "Requests"], ["input", "Input"], ["prompt", "Prompt"], ["cache_read", "Cache read"], ["cache_write", "Cache write"], ["output", "Output"], ["tokens", "Tokens"], ["cost_usd", "Cost"]];
  const USAGE_COLUMNS = ["Requests", "Input", "Cache read", "Cache write", "Output", "Cost"];
  const PERIODS = [[1, "Monthly"], [3, "Every 3 months"], [6, "Every 6 months"], [12, "Yearly"]];
  const CONFIDENCE = { high: "good", medium: "", low: "warn" };
  const CYCLES_PREVIEW = 10;
  const DAY = 86400;
  const SHORT = { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" };
  const admin = root.dataset.admin === "1";
  const reduced = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

  const params = new URLSearchParams(location.search);
  const isDay = (s) => /^\d{4}-\d{2}-\d{2}$/.test(s || "");
  const state = {
    days: RANGES.includes(Number(params.get("days"))) ? Number(params.get("days")) : 30,
    account: Number(params.get("account")) || 0,
    start: isDay(params.get("start")) ? params.get("start") : "",
    end: isDay(params.get("end")) ? params.get("end") : "",
    metric: "cost",
    vpd: "",
    editing: 0,
    allCycles: false,
    fetched: "",
  };
  let data = null;
  let detail = null;
  let controller = null;
  let detailController = null;

  /* —— Formatting —— */
  function cssVar(name) {
    return getComputedStyle(root).getPropertyValue(name).trim() || "#888";
  }
  function providerColor(id) {
    let i = PROVIDER_ORDER.indexOf(id);
    if (i < 0) i = [...String(id)].reduce((a, c) => (a * 31 + c.charCodeAt(0)) >>> 0, 7);
    return cssVar(PALETTE[i % PALETTE.length]);
  }
  function num(v) {
    return v === null || v === undefined || v === "" || !Number.isFinite(Number(v)) ? null : Number(v);
  }
  function money(v) {
    const n = num(v);
    if (n === null) return "—";
    if (n > 0 && n < 0.01) return "<$0.01";
    return (n < 0 ? "-$" : "$") + moneyFmt.format(Math.abs(n));
  }
  function perMonth(v) {
    return num(v) === null ? "—" : money(v) + "/mo";
  }
  function compact(v) {
    const n = num(v);
    return n === null ? "—" : compactFmt.format(n);
  }
  function pct(v) {
    const n = num(v);
    return n === null ? "—" : Math.round(n) + "%";
  }
  // A 0..1 fraction as a whole percent; a nonzero sliver never reads "0%".
  function share(v) {
    const n = num(v);
    if (n === null) return "—";
    return n > 0 && n < 0.005 ? "<1%" : Math.round(n * 100) + "%";
  }
  function times(v, digits = 2) {
    const n = num(v);
    return n === null ? "—" : n.toFixed(digits) + "x";
  }
  function plural(n, word) {
    return `${intFmt.format(n)} ${word}${n === 1 ? "" : "s"}`;
  }
  function tokenText(t) {
    t = t || {};
    return [`${compact(t.input)} in`, `${compact(t.cache_read)} cache read`, t.cache_write ? `${compact(t.cache_write)} cache write` : "", `${compact(t.output)} out`].filter(Boolean).join(" · ");
  }
  // A unix second count or an ISO string, in the chosen time zone.
  function when(value, opts) {
    const d = new Date(typeof value === "number" ? value * 1000 : value);
    return Number.isNaN(d.getTime()) ? "" : d.toLocaleString([], opts);
  }
  // Report and range days are UTC calendar days.
  function dayLabel(day) {
    return new Date(String(day).slice(0, 10) + "T00:00:00Z").toLocaleDateString([], { month: "short", day: "numeric", timeZone: "UTC" });
  }
  // An exclusive end timestamp as the inclusive day before it.
  function lastDay(endIso) {
    return new Date(Date.parse(endIso) - DAY * 1000).toISOString().slice(0, 10);
  }
  function ago(value) {
    const t = Date.parse(value);
    if (!t) return "";
    const s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < DAY) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / DAY) + "d ago";
  }
  function resetText(unix) {
    const t = num(unix);
    if (!t) return "";
    const s = t - Date.now() / 1000;
    if (s <= 0) return "reset " + when(t, SHORT);
    if (s < 3600) return `resets in ${Math.max(1, Math.round(s / 60))}m`;
    if (s < DAY) return `resets in ${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m`;
    return "resets " + when(t, { weekday: "short", hour: "numeric", minute: "2-digit" });
  }
  function capitalize(s) {
    s = String(s || "");
    return s.charAt(0).toUpperCase() + s.slice(1);
  }
  function niceMax(v) {
    if (v <= 0) return 1;
    const exp = Math.pow(10, Math.floor(Math.log10(v)));
    const step = [1, 1.2, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].find((c) => v / exp <= c);
    return step * exp;
  }
  function trendSvg(values, color) {
    const max = Math.max(0, ...values);
    if (values.length < 2 || !max) return "";
    const pts = values.map((v, i) => `${((i * 120) / (values.length - 1)).toFixed(1)} ${(23 - (v / max) * 21).toFixed(1)}`);
    return `<svg class="uz-trend" viewBox="0 0 120 24" preserveAspectRatio="none" aria-hidden="true"><path d="M${pts.join(" L")}" stroke="${color}" vector-effect="non-scaling-stroke"/></svg>`;
  }
  function accountById(id) {
    return (data?.accounts || []).find((a) => a.id === id) || null;
  }
  function editable(a) {
    return Boolean(a && (a.own || admin));
  }

  /* —— Requests —— */
  async function errorText(r, fallback) {
    try {
      const body = await r.json();
      if (typeof body.error === "string" && body.error) return body.error;
      if (typeof body.detail === "string") return body.detail;
    } catch (_) {}
    return fallback;
  }
  async function post(url, body, fallback = "Could not save. Try again.") {
    let r;
    try {
      r = await fetch(url, {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken() },
        body: JSON.stringify(body),
      });
    } catch (_) {
      throw new Error("Could not reach Fuse. Try again.");
    }
    if (r.status === 401) {
      location.assign("/login");
      throw new Error("Signed out.");
    }
    if (!r.ok) throw new Error(await errorText(r, fallback));
    return r.json().catch(() => ({}));
  }

  /* —— Page frame —— */
  root.innerHTML = `
    <header class="uz-bar">
      <p class="uz-caption" data-plans-status aria-live="polite">Loading plans…</p>
      <div class="uz-controls">
        <div class="uz-seg uz-range pl-range" role="group" aria-label="Measure capacity over" data-pl-range>
          ${RANGES.map((d) => `<button type="button" data-days="${d}" aria-pressed="false" title="Quota cycles of the last ${d} days">${d}d</button>`).join("")}
        </div>
      </div>
    </header>
    <section class="uz-stats pl-stats" aria-label="Summary" data-pl-stats></section>
    <section class="uz-panel" aria-labelledby="pl-value-title">
      <header class="uz-panel-head"><div><h2 id="pl-value-title">Value per dollar</h2><p class="uz-sub" data-pl-vpd-sub></p></div><div class="uz-panel-tools" data-pl-vpd-tools></div></header>
      <div data-pl-tiers></div>
    </section>
    <section class="uz-panel" aria-labelledby="pl-ladder-title">
      <header class="uz-panel-head"><div><h2 id="pl-ladder-title">Tier ladders</h2><p class="uz-sub">What a step up costs, next to what it gives</p></div></header>
      <div data-pl-ladders></div>
    </section>
    <section class="pl-accounts" aria-labelledby="pl-accounts-title">
      <header class="pl-head"><h2 id="pl-accounts-title">Accounts</h2><p class="uz-sub">Quota now, what 100% of each window is worth, and use over the chosen range</p></header>
      <div class="pl-cards" data-pl-cards></div>
    </section>
    <section class="uz-panel pl-detail" id="pl-detail" data-pl-detail aria-labelledby="pl-detail-title" hidden></section>`;

  function syncPressed(group, attr, value) {
    root.querySelectorAll(`${group} [${attr}]`).forEach((b) => {
      const on = b.getAttribute(attr) === String(value);
      b.classList.toggle("on", on);
      b.setAttribute("aria-pressed", on ? "true" : "false");
    });
  }
  function syncUrl() {
    const q = new URLSearchParams(location.search);
    state.days === 30 ? q.delete("days") : q.set("days", state.days);
    state.account ? q.set("account", state.account) : q.delete("account");
    state.account && state.start ? q.set("start", state.start) : q.delete("start");
    state.account && state.end ? q.set("end", state.end) : q.delete("end");
    history.replaceState(null, "", location.pathname + (q.toString() ? "?" + q : "") + location.hash);
  }

  /* —— Summary —— */
  function stat(label, value, sub) {
    return `<div class="uz-stat"><p class="uz-stat-top"><span>${esc(label)}</span></p><p class="uz-stat-value">${value}</p><p class="uz-stat-sub">${esc(sub)}</p></div>`;
  }
  function renderCaption() {
    const measured = data.tiers.filter((t) => Object.keys(t.by_window || {}).length).length;
    $("[data-plans-status]").innerHTML = `<b>Last ${data.days} days</b> of quota cycles · ${plural(data.accounts.length, "account")} · ${plural(measured, "plan")} measured`;
  }
  function renderStats() {
    const t = data.totals || {};
    const accounts = data.accounts;
    const priced = accounts.filter((a) => a.month.cost_usd).length;
    const possible = accounts.filter((a) => num(a.month.possible_usd) !== null).reduce((s, a) => s + a.month.possible_usd, 0);
    const util = num(t.utilization);
    $("[data-pl-stats]").innerHTML =
      stat("Plan cost", priced ? `${money(t.cost_usd)}<small>/mo</small>` : "—", priced ? `${priced} of ${plural(accounts.length, "account")} priced` : "No prices yet") +
      stat("API value used", money(t.realized_usd), `Last ${data.days} days at API prices`) +
      stat("Value per $1 at full use", times(t.value_per_dollar), t.possible_usd ? `${perMonth(t.possible_usd)} possible` : "Not measured yet") +
      stat("Realized per $1", times(t.realized_per_dollar), "What each $1 bought") +
      stat("Utilization", util === null ? "—" : share(util), util === null ? "Not measured yet" : `of ${perMonth(possible)} possible`);
  }

  /* —— Value per dollar, by tier —— */
  function tierName(t) {
    return `${t.provider_label} ${t.label}`;
  }
  function bar(value, top, fill, mark) {
    const w = Math.max(0, Math.min(100, ((num(value) || 0) / top) * 100)).toFixed(2);
    const line = mark === undefined ? "" : `<line class="one" x1="${mark}%" x2="${mark}%" y1="-3" y2="13"/>`;
    return `<svg class="pl-bar" aria-hidden="true"><rect class="track" width="100%" height="100%" rx="3"/><rect width="${w}%" height="100%" rx="3" fill="${fill}"/>${line}</svg>`;
  }
  // What plans are compared on: a month at full use, or 100% of one window length.
  function vpdViews() {
    const keys = [...new Set((data.tiers || []).flatMap((t) => Object.keys(t.by_window || {})))];
    const at = (k) => (VIEW_ORDER.includes(k) ? VIEW_ORDER.indexOf(k) : VIEW_ORDER.length);
    return ["month", ...keys.sort((a, b) => at(a) - at(b) || a.localeCompare(b))];
  }
  function vpdValue(t, view) {
    if (view === "month") return num(t.value_per_dollar);
    const w = (t.by_window || {})[view];
    return w && t.monthly_usd ? w.usd / t.monthly_usd : null;
  }
  function vpdLabel(view) {
    if (view === "month") return "Full month";
    const t = (data.tiers || []).find((x) => (x.by_window || {})[view]);
    return t ? t.by_window[view].label : view;
  }
  function renderTiers() {
    const el = $("[data-pl-tiers]");
    const tiers = data.tiers || [];
    const views = vpdViews();
    const count = (v) => tiers.filter((t) => vpdValue(t, v) !== null).length;
    // Until one is picked: the view that measures the most plans, a month on a tie.
    const view = views.includes(state.vpd) ? state.vpd : views.reduce((best, v) => (count(v) > count(best) ? v : best), "month");
    const month = view === "month";
    $("[data-pl-vpd-tools]").innerHTML = views.length > 1
      ? `<div class="uz-seg uz-seg-sm" role="group" aria-label="Compare plans on">${views
          .map((v) => `<button type="button" data-pl-vpd="${esc(v)}" class="${v === view ? "on" : ""}" aria-pressed="${v === view}">${esc(vpdLabel(v))}</button>`)
          .join("")}</div>`
      : "";
    $("[data-pl-vpd-sub]").textContent = month
      ? "API value of each plan at full use, per $1 it costs"
      : `What 100% of one ${vpdLabel(view).toLowerCase()} window is worth at API prices, per $1 of the monthly price`;
    const measured = tiers.filter((t) => vpdValue(t, view) !== null).sort((a, b) => vpdValue(b, view) - vpdValue(a, view));
    const waiting = tiers.filter((t) => vpdValue(t, view) === null).map(tierName);
    const seen = new Set(tiers.map((t) => t.plan_id));
    data.accounts.forEach((a) => {
      if (!a.plan.plan_id || seen.has(a.plan.plan_id)) return;
      seen.add(a.plan.plan_id);
      waiting.push(`${a.provider_label} ${a.plan.label}`);
    });
    const top = Math.max(month ? 1 : 0, ...measured.map((t) => vpdValue(t, view))) * 1.05;
    const one = ((1 / top) * 100).toFixed(2);
    const key = month
      ? '<p class="uz-note pl-key"><i aria-hidden="true"></i>The mark is 1x: the plan pays back its price in API use.</p>'
      : '<p class="uz-note pl-key">Measured on Fuse\'s own traffic: value and tokens follow the models it sent.</p>';
    let html = measured.length
      ? `<ol class="pl-vpd">${measured
          .map((t) => {
            const color = providerColor(t.provider);
            const flag = t.confirmed ? "" : ' · <span class="pl-flag">list price unconfirmed</span>';
            const w = (t.by_window || {})[view];
            const detail = month
              ? `up to ${perMonth(t.possible_usd)} of API use`
              : [`${money(w.usd)} per 100%`, tokenText(w.tokens), `${esc(w.confidence)} confidence`, w.rolling ? "rolling" : ""].filter(Boolean).join(" · ");
            return `<li class="pl-vpd-row">
              <p class="pl-vpd-head"><span class="pl-vpd-name"><i class="uz-dot" style="background:${color}"></i>${esc(tierName(t))}</span><b>${times(vpdValue(t, view))}</b></p>
              ${bar(vpdValue(t, view), top, color, month ? one : undefined)}
              <p class="pl-vpd-sub">${perMonth(t.monthly_usd)} · ${detail} · ${plural(t.accounts, "account")}${flag}</p>
            </li>`;
          })
          .join("")}</ol>${key}`
      : '<p class="uz-empty">No plan is measured yet. A plan is measured once one of its windows moves with Fuse traffic.</p>';
    if (waiting.length) html += `<p class="pl-waiting"><b>${month ? "Not measured yet" : `No ${esc(vpdLabel(view).toLowerCase())} measurement yet`}:</b> ${waiting.map(esc).join(", ")}</p>`;
    el.innerHTML = html;
  }

  /* —— Tier ladders —— */
  function providerLabel(id) {
    const hit = (data.tiers || []).find((t) => t.provider === id) || data.accounts.find((a) => a.provider === id);
    return hit ? hit.provider_label : id;
  }
  function said(v) {
    return `${Number(num(v).toFixed(1))}x`;
  }
  function ladderHtml(l) {
    const who = providerLabel(l.provider);
    const color = providerColor(l.provider);
    const base = l.steps[0];
    const top = Math.max(1, ...l.steps.flatMap((s) => [num(s.price_x) || 0, num(s.capacity_x) || 0])) * 1.05;
    const steps = l.steps
      .map((s, i) => {
        const notes = [];
        if (i && num(s.published_x) !== null) notes.push(`${esc(who)} says ${said(s.published_x)}`);
        if (s.confidence) notes.push(`${esc(s.confidence)} confidence`);
        if (num(s.mix_similarity) !== null && s.mix_similarity < 0.8) notes.push(`<span class="pl-flag">model mix differs from ${esc(base.label)}, so compare loosely</span>`);
        if (!i) {
          return `<li class="pl-step"><p><strong>${esc(s.label)}</strong>: the base, ${perMonth(s.monthly_usd)} for ${money(s.capacity_usd)} per ${esc(l.label.toLowerCase())} window</p>
            ${notes.length ? `<p class="pl-step-notes">${notes.join(" · ")}</p>` : ""}</li>`;
        }
        return `<li class="pl-step">
          <p><strong>${esc(s.label)}</strong>: costs <b>${times(s.price_x, 1)}</b>, gives <b>${times(s.capacity_x, 1)}</b> ${esc(l.label)}</p>
          <div class="pl-pair">
            <span>Price</span>${bar(s.price_x, top, cssVar("--uz-other"))}<span class="num">${times(s.price_x, 1)}</span>
            <span>Capacity</span>${bar(s.capacity_x, top, color)}<span class="num">${times(s.capacity_x, 1)}</span>
          </div>
          <p class="pl-step-notes">${notes.join(" · ")}</p>
        </li>`;
      })
      .join("");
    return `<article class="pl-ladder"><h3><i class="uz-dot" style="background:${color}"></i>${esc(who)} · ${esc(l.label)}</h3><ol class="pl-steps">${steps}</ol></article>`;
  }
  function renderLadders() {
    const ladders = data.ladders || [];
    $("[data-pl-ladders]").innerHTML = ladders.length
      ? `<div class="pl-ladders">${ladders.map(ladderHtml).join("")}</div>`
      : '<p class="uz-empty">A ladder shows once two tiers of one provider are measured.</p>';
  }

  /* —— Account cards —— */
  function windowHtml(w) {
    const p = num(w.pct);
    const cap = w.capacity;
    const sub = [resetText(w.reset_at), w.rolling ? '<span title="Each unit comes back one window after it was used">rolling</span>' : ""].filter(Boolean).join(" · ");
    let capHtml = '<p class="pl-cap uz-quiet">Capacity: measuring</p>';
    if (cap) {
      const why = `${plural(cap.cycles, "cycle")}, ${pct(cap.pct_measured)} of the window measured` + (cap.spread ? `; middle half ${money(cap.spread[0])} to ${money(cap.spread[1])}` : "");
      const tokens = tokenText(cap.tokens);
      capHtml = `<p class="pl-cap"><span><b>${money(cap.usd)}</b> per 100%</span><span class="uz-badge ${CONFIDENCE[cap.confidence] || ""}" title="${esc(why)}">${esc(cap.confidence)} confidence</span></p>
        <p class="pl-tokens">${tokens} <span class="visually-hidden">tokens per 100%</span></p>`;
    }
    const fill = Math.max(0, Math.min(100, p || 0));
    return `<div class="pl-win">
      <p class="pl-win-top"><span>${esc(w.label)}</span><b>${p === null ? "No reading" : pct(p) + " used"}</b></p>
      <div class="pl-meter${p >= 90 ? " is-high" : ""}" role="meter" aria-label="${esc(w.label)} quota used" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${fill}"><span style="width:${fill}%"></span></div>
      ${sub ? `<p class="pl-win-sub">${sub}</p>` : ""}
      ${capHtml}
    </div>`;
  }
  function planHtml(a) {
    const p = a.plan;
    const name = p.label || (p.detected ? capitalize(p.detected) : "");
    let source = "no price";
    if (p.price_source === "own") source = p.period_months > 1 ? `your price, billed every ${p.period_months} months` : "your price";
    else if (p.price_source === "list") source = p.list_confirmed ? "list price" : "list price, unconfirmed";
    let head = `<strong>${esc(name)}</strong>`;
    if (!name) head = editable(a) ? `<button type="button" class="pl-pick" data-pl-edit="${a.id}">Pick a plan</button>` : "<strong>No plan</strong>";
    return `<div class="pl-plan">${head}${num(p.monthly_usd) !== null ? `<span>${perMonth(p.monthly_usd)}</span>` : ""}<small>${esc(!p.label && p.detected ? "detected, not in the catalog" : source)}</small></div>`;
  }
  function historyHtml(a) {
    const values = (a.history || []).map((h) => num(h.usd)).filter((v) => v !== null);
    if (values.length < 2) return "";
    const key = HISTORY_KEYS.find((k) => a.windows.some((w) => w.k === k && w.capacity)) || a.windows.find((w) => w.capacity)?.k;
    const label = a.windows.find((w) => w.k === key)?.label || "Window";
    return `<div class="pl-hist"><span>${esc(label)} capacity by cycle<span class="visually-hidden">: ${esc(values.map(money).join(", "))}</span></span>${trendSvg(values, providerColor(a.provider))}<b>${money(values[values.length - 1])}</b></div>`;
  }
  function editForm(a) {
    const p = a.plan;
    const plans = (data.catalog || []).filter((c) => c.provider === a.provider);
    const chosen = p.confirmed ? p.plan_id : null;
    const auto = p.detected ? `Automatic (detected “${p.detected}”)` : "Automatic";
    const price = p.price_source === "own" && num(p.price_usd) !== null ? String(p.price_usd) : "";
    return `<form class="pl-edit" id="pl-edit-${a.id}" data-pl-form="${a.id}"${state.editing === a.id ? "" : " hidden"}>
      <label>Plan<select name="plan_id"><option value="">${esc(auto)}</option>${plans
        .map((c) => `<option value="${c.id}"${c.id === chosen ? " selected" : ""}>${esc(c.label)} · ${perMonth(c.monthly_usd)}</option>`)
        .join("")}</select></label>
      <div class="pl-edit-row">
        <label>Price paid (USD)<input type="number" name="price_usd" min="0" step="0.01" inputmode="decimal" placeholder="List price" value="${esc(price)}"></label>
        <label>Billed<select name="period_months">${PERIODS.map(([n, l]) => `<option value="${n}"${n === (p.period_months || 1) ? " selected" : ""}>${l}</option>`).join("")}</select></label>
      </div>
      <p class="pl-hint">The price covers one billing period. Leave it empty to use the list price.</p>
      <label class="check"><input type="checkbox" name="fuse_only"${a.fuse_only ? " checked" : ""}>Used only through Fuse</label>
      <p class="pl-msg" role="alert" data-pl-msg></p>
      <div class="pl-actions"><button type="submit" class="btn sm">Save</button><button type="button" class="btn ghost sm" data-pl-cancel="${a.id}">Cancel</button></div>
    </form>`;
  }
  function cardHtml(a) {
    const m = a.month;
    const open = state.account === a.id;
    const notes = [];
    if (num(a.offsite_share) > 0.05) notes.push(`<p class="pl-note warn">${share(a.offsite_share)} of quota use came from outside Fuse. That use is left out of capacity.</p>`);
    if (num(a.unmetered_share) > 0) notes.push(`<p class="pl-note">${share(a.unmetered_share)} of requests had no token counts.</p>`);
    const owner = admin && !a.own && a.owner ? `<p class="uz-sub">${esc(a.owner)}</p>` : "";
    return `<article class="uz-card pl-card${a.disabled ? " is-off" : ""}" aria-labelledby="pl-card-${a.id}">
      <header class="pl-card-head">
        <div class="pl-card-id">
          <p class="pl-provider"><i class="uz-dot" style="background:${providerColor(a.provider)}"></i>${esc(a.provider_label)}${a.disabled ? ' <span class="uz-badge">Disabled</span>' : ""}</p>
          <h3 id="pl-card-${a.id}" title="${esc(a.name)}">${esc(a.name)}</h3>
          ${owner}
        </div>
        ${planHtml(a)}
      </header>
      <div class="pl-wins">${a.windows.length ? a.windows.map(windowHtml).join("") : '<p class="pl-note">No quota reading yet.</p>'}</div>
      <dl class="pl-month">
        <div><dt>Used, ${data.days}d</dt><dd>${money(m.realized_usd)}</dd></div>
        <div><dt>Possible/mo</dt><dd>${money(m.possible_usd)}</dd></div>
        <div><dt>Per $1</dt><dd>${times(m.value_per_dollar)}</dd></div>
        <div><dt>Utilization</dt><dd>${share(m.utilization)}</dd></div>
      </dl>
      ${notes.join("")}
      ${historyHtml(a)}
      <footer class="pl-card-foot">
        <span class="uz-sub">${a.read_at ? "Read " + esc(ago(a.read_at)) : "Not read yet"}</span>
        <span class="pl-actions">
          ${editable(a) ? `<button type="button" class="btn ghost sm" data-pl-edit="${a.id}" aria-expanded="${state.editing === a.id}" aria-controls="pl-edit-${a.id}">Edit plan</button>` : ""}
          ${editable(a) ? `<button type="button" class="btn ghost sm" data-pl-open="${a.id}" aria-expanded="${open}" aria-controls="pl-detail">${open ? "Hide details" : "Details"}</button>` : ""}
        </span>
      </footer>
      ${editable(a) ? editForm(a) : ""}
    </article>`;
  }
  function renderCards() {
    const el = $("[data-pl-cards]");
    if (!data.accounts.length) {
      el.innerHTML = '<p class="uz-empty">Plans fill in as Fuse reads each subscription account\'s quota; weekly values need about a week of use.</p>';
      return;
    }
    if (state.editing && !accountById(state.editing)) state.editing = 0;
    el.innerHTML = data.accounts.map(cardHtml).join("");
  }
  function syncOpenButtons() {
    root.querySelectorAll("[data-pl-open]").forEach((b) => {
      const open = Number(b.dataset.plOpen) === state.account;
      b.setAttribute("aria-expanded", open ? "true" : "false");
      b.textContent = open ? "Hide details" : "Details";
    });
  }
  function toggleEdit(id, show) {
    const form = root.querySelector(`[data-pl-form="${id}"]`);
    const btn = root.querySelector(`.pl-card-foot [data-pl-edit="${id}"]`);
    if (!form) return;
    show = show ?? form.hidden;
    form.hidden = !show;
    btn?.setAttribute("aria-expanded", show ? "true" : "false");
    state.editing = show ? id : 0;
    if (show) form.querySelector("select").focus();
    else {
      form.reset();
      form.querySelector("[data-pl-msg]").textContent = "";
      btn?.focus();
    }
  }
  function planBody(form) {
    const field = (name) => form.elements.namedItem(name);
    return {
      plan_id: field("plan_id").value ? Number(field("plan_id").value) : null,
      price_usd: field("price_usd").value.trim(),
      period_months: Number(field("period_months").value) || 1,
      fuse_only: field("fuse_only").checked,
    };
  }
  async function savePlan(form) {
    const id = Number(form.dataset.plForm);
    const msg = form.querySelector("[data-pl-msg]");
    const btn = form.querySelector('[type="submit"]');
    msg.textContent = "";
    btn.disabled = true;
    try {
      await post(`/plans/account/${id}`, planBody(form));
      state.editing = 0;
      await load();
      root.querySelector(`.pl-card-foot [data-pl-edit="${id}"]`)?.focus();
    } catch (err) {
      msg.textContent = err.message;
      btn.disabled = false;
    }
  }

  /* —— Account detail —— */
  function openDetail(id, focus = true) {
    if (state.account !== id) {
      state.start = "";
      state.end = "";
      state.allCycles = false;
    }
    state.account = id;
    detail = null;
    syncUrl();
    syncOpenButtons();
    const box = $("[data-pl-detail]");
    renderDetailShell();
    box.hidden = false;
    loadDetail();
    if (focus) {
      box.scrollIntoView({ block: "start", behavior: reduced() ? "auto" : "smooth" });
      box.querySelector("#pl-detail-title").focus({ preventScroll: true });
    }
  }
  function closeDetail() {
    const id = state.account;
    if (detailController) detailController.abort();
    state.account = 0;
    detail = null;
    const box = $("[data-pl-detail]");
    box.hidden = true;
    box.innerHTML = "";
    syncUrl();
    syncOpenButtons();
    root.querySelector(`[data-pl-open="${id}"]`)?.focus();
  }
  function renderDetailShell() {
    const a = accountById(state.account);
    $("[data-pl-detail]").innerHTML = `
      <header class="uz-panel-head">
        <div><h2 id="pl-detail-title" tabindex="-1">${esc(a.name)}</h2><p class="uz-sub">${esc(a.provider_label)}${a.plan.label ? " · " + esc(a.plan.label) : ""}</p></div>
        <div class="uz-panel-tools"><button type="button" class="btn ghost sm" data-pl-close>Close</button></div>
      </header>
      <form class="pl-dates" data-pl-dates>
        <label>From<input type="date" name="start" value="${esc(state.start)}" required></label>
        <label>To<input type="date" name="end" value="${esc(state.end)}" required></label>
        <button type="submit" class="btn ghost sm">Show</button>
      </form>
      <div class="pl-detail-body" data-pl-detail-body><p class="uz-empty">Loading…</p></div>`;
  }
  async function loadDetail() {
    const id = state.account;
    if (detailController) detailController.abort();
    const own = (detailController = new AbortController());
    const q = new URLSearchParams();
    if (state.start) q.set("start", state.start);
    if (state.end) q.set("end", state.end);
    const body = $("[data-pl-detail-body]");
    body.setAttribute("aria-busy", "true");
    try {
      const r = await fetch(`/plans/account/${id}${q.toString() ? "?" + q : ""}`, { signal: own.signal });
      if (r.status === 401) {
        location.assign("/login");
        return;
      }
      if (!r.ok) throw new Error(r.status === 404 ? "This account is not available." : await errorText(r, "The account could not be loaded. Try again shortly."));
      const fresh = await r.json();
      if (own !== detailController) return;
      detail = fresh;
      renderDetail();
    } catch (err) {
      if (err.name === "AbortError") return;
      body.innerHTML = `<p class="uz-empty">${esc(err instanceof TypeError ? "The account could not be loaded. Try again shortly." : err.message)}</p>`;
    } finally {
      if (own === detailController) body.removeAttribute("aria-busy");
    }
  }
  function renderDetail() {
    const box = $("[data-pl-detail]");
    const dates = box.querySelector("[data-pl-dates]");
    dates.elements.namedItem("start").value = detail.start.slice(0, 10);
    dates.elements.namedItem("end").value = lastDay(detail.end);
    box.querySelector("[data-pl-detail-body]").innerHTML = quotaBlock() + cyclesBlock() + usageBlock() + compareBlock(editable(accountById(detail.id)));
    drawQuota();
    drawDaily();
  }

  /* Quota % per window (stepped lines) over Fuse cost per hour (bars). */
  function quotaBlock() {
    const legend =
      (detail.windows || []).map((w, i) => `<span><i class="uz-dot" style="background:${cssVar(WINDOW_COLORS[i % WINDOW_COLORS.length])}"></i>${esc(w.label)} used</span>`).join("") +
      `<span><i class="uz-dot" style="background:${cssVar("--uz-s4")}"></i>Fuse cost per hour</span>`;
    return `<section class="pl-block" aria-labelledby="pl-quota-title">
      <div class="pl-block-head"><div><h3 id="pl-quota-title">Quota and Fuse cost</h3><p class="uz-sub">Each window's reading over time, above what Fuse sent each hour at API prices</p></div></div>
      <div class="pl-plot" data-pl-quota></div>
      <div class="uz-legend">${legend}</div>
      <p class="pl-readout" data-pl-readout></p>
    </section>`;
  }
  function lastAtOrBefore(points, t) {
    let lo = 0;
    let hi = points.length - 1;
    if (hi < 0 || points[0][0] > t) return null;
    while (lo < hi) {
      const mid = (lo + hi + 1) >> 1;
      if (points[mid][0] <= t) lo = mid;
      else hi = mid - 1;
    }
    return points[lo];
  }
  function drawQuota() {
    const el = $("[data-pl-quota]");
    const out = $("[data-pl-readout]");
    if (!el || !detail) return;
    const w = Math.floor(el.clientWidth);
    if (w < 120) return;
    const t0 = Date.parse(detail.start) / 1000;
    const t1 = Date.parse(detail.end) / 1000;
    const valid = (p) => Array.isArray(p) && Number.isFinite(p[0]) && Number.isFinite(p[1]);
    const spans = Object.fromEntries((accountById(detail.id)?.windows || []).map((win) => [win.k, num(win.span)]));
    const wins = (detail.windows || []).map((win, i) => ({
      label: win.label,
      color: cssVar(WINDOW_COLORS[i % WINDOW_COLORS.length]),
      gap: spans[win.k] || 6 * 3600,
      points: (win.points || []).filter(valid),
    }));
    const hours = (detail.hourly || []).filter(valid);
    if (!wins.some((x) => x.points.length) && !hours.length) {
      el.innerHTML = '<p class="uz-empty">No quota readings or Fuse usage in this range.</p>';
      out.textContent = "";
      return;
    }
    const h = w < 560 ? 220 : 260;
    const costTop = niceMax(Math.max(0, ...hours.map((x) => x[1])));
    const left = Math.max(4, money(costTop).length) * 6.4 + 12;
    const right = 6;
    const top = 8;
    const bottom = 22;
    const gap = 16;
    const band = h - top - bottom - gap;
    const pctH = Math.round(band * 0.68);
    const costH = band - pctH;
    const plotW = w - left - right;
    const base = top + pctH + gap + costH;
    const X = (t) => left + ((t - t0) / (t1 - t0)) * plotW;
    const Y = (p) => top + pctH - (Math.max(0, Math.min(100, p)) / 100) * pctH;
    const names = wins.map((x) => x.label).join(" and ");
    let svg = `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="${esc(`${names} quota used, and Fuse cost per hour, ${dayLabel(detail.start)} to ${dayLabel(lastDay(detail.end))}`)}">`;
    [0, 50, 100].forEach((p) => {
      const gy = Math.round(Y(p)) + 0.5;
      svg += `<line class="grid${p ? "" : " base"}" x1="${left}" x2="${w - right}" y1="${gy}" y2="${gy}"/><text class="axis" x="${left - 8}" y="${gy + 3.5}" text-anchor="end" aria-hidden="true">${p}%</text>`;
    });
    const cy = Math.round(base - costH) + 0.5;
    svg += `<line class="grid" x1="${left}" x2="${w - right}" y1="${cy}" y2="${cy}"/><text class="axis" x="${left - 8}" y="${cy + 3.5}" text-anchor="end" aria-hidden="true">${esc(money(costTop))}</text>`;
    svg += `<line class="grid base" x1="${left}" x2="${w - right}" y1="${base + 0.5}" y2="${base + 0.5}"/>`;
    const barW = Math.max(1, (3600 / (t1 - t0)) * plotW - 0.5);
    const fill = cssVar("--uz-s4");
    hours.forEach(([t, usd]) => {
      if (t < t0 || t >= t1 || !usd) return;
      const bh = Math.max(1, (usd / costTop) * costH);
      svg += `<rect x="${X(t).toFixed(1)}" y="${(base - bh).toFixed(1)}" width="${barW.toFixed(1)}" height="${bh.toFixed(1)}" fill="${fill}"/>`;
    });
    // Step after each reading. A reading holds for at most one window span
    // (6 hours if unknown): a longer gap breaks the line, since a reset fell in it.
    wins.forEach((win) => {
      let d = "";
      let prev = null;
      win.points.forEach(([t, p]) => {
        const x = X(t).toFixed(1);
        const y = Y(p).toFixed(1);
        d += prev === null || t - prev > win.gap ? `M${x} ${y}h1` : `H${x}V${y}`;
        prev = t;
      });
      svg += `<path class="line" d="${d}" stroke="${win.color}"/>`;
    });
    const days = Math.round((t1 - t0) / DAY);
    const every = Math.max(1, Math.ceil(days / Math.max(2, Math.floor(plotW / 72))));
    for (let i = 0; i < days; i += every) {
      const t = t0 + i * DAY;
      svg += `<text class="axis" x="${X(t).toFixed(1)}" y="${h - 6}" text-anchor="${i ? "middle" : "start"}" aria-hidden="true">${esc(dayLabel(new Date(t * 1000).toISOString()))}</text>`;
    }
    svg += `<line class="cursor" x1="0" x2="0" y1="${top}" y2="${base}" visibility="hidden"/></svg>`;
    el.innerHTML = svg;

    const node = el.querySelector("svg");
    const cursor = node.querySelector(".cursor");
    const idle = "Point at the chart to read a moment.";
    out.textContent = idle;
    const read = (ev) => {
      const x = ev.clientX - node.getBoundingClientRect().left;
      if (x < left || x > w - right) return hide();
      const t = t0 + ((x - left) / plotW) * (t1 - t0);
      cursor.setAttribute("x1", x);
      cursor.setAttribute("x2", x);
      cursor.setAttribute("visibility", "visible");
      const parts = wins.map((win) => {
        const p = lastAtOrBefore(win.points, t);
        return p ? `${win.label} ${pct(p[1])}` : "";
      });
      const hour = hours.find(([ht]) => t >= ht && t < ht + 3600);
      parts.push(`${money(hour ? hour[1] : 0)} Fuse cost that hour`);
      out.textContent = `${when(t, SHORT)} · ${parts.filter(Boolean).join(" · ")}`;
    };
    const hide = () => {
      cursor.setAttribute("visibility", "hidden");
      out.textContent = idle;
    };
    node.addEventListener("pointermove", read);
    node.addEventListener("pointerdown", read);
    node.addEventListener("pointerleave", hide);
  }

  function cyclesTable() {
    const cycles = detail.cycles || [];
    if (!cycles.length) return '<p class="uz-empty">No quota cycles in this range.</p>';
    const shown = state.allCycles ? cycles : cycles.slice(0, CYCLES_PREVIEW);
    const rows = shown
      .map((c) => {
        const notes = [
          c.closed ? "" : "open",
          c.rolling ? "rolling" : "",
          c.clean ? "" : "not counted",
          c.offsite_pct > 0 ? `${pct(c.offsite_pct)} outside Fuse` : "",
          c.unmetered ? `${intFmt.format(c.unmetered)} without token counts` : "",
          num(c.peak_share) ? `${share(c.peak_share)} in peak hours` : "",
        ].filter(Boolean);
        return `<tr>
          <td>${esc(c.label)}</td>
          <td>${esc(when(c.start, SHORT))}</td>
          <td>${esc(when(c.end, SHORT))}</td>
          <td class="num">${pct(c.pct)}</td>
          <td class="num">${money(c.cost_usd)}</td>
          <td class="num">${money(c.capacity_usd)}</td>
          <td class="num">${intFmt.format(c.events || 0)}</td>
          <td class="pl-cell-notes">${notes.length ? esc(notes.join(", ")) : '<span class="uz-quiet">—</span>'}</td>
        </tr>`;
      })
      .join("");
    const more = cycles.length > CYCLES_PREVIEW
      ? `<button type="button" class="uz-more" data-pl-more-cycles aria-expanded="${state.allCycles}">${state.allCycles ? "Show fewer" : `Show all ${cycles.length}`}</button>`
      : "";
    return `<div class="pl-scroll"><table class="uz-table">
      <thead><tr><th scope="col">Window</th><th scope="col">Started</th><th scope="col">Last reading</th><th scope="col" class="num">Used</th><th scope="col" class="num">Fuse cost</th><th scope="col" class="num">100% worth</th><th scope="col" class="num">Requests</th><th scope="col">Notes</th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>${more}`;
  }
  function cyclesBlock() {
    return `<section class="pl-block" aria-labelledby="pl-cycles-title">
      <div class="pl-block-head"><div><h3 id="pl-cycles-title">Cycles</h3><p class="uz-sub">One row per window cycle. Only clean cycles count toward capacity.</p></div></div>
      <div data-pl-cycles>${cyclesTable()}</div>
    </section>`;
  }

  /* Fuse's usage, laid out like a provider's usage page. */
  function usageBlock() {
    const u = detail.usage || {};
    const t = u.totals || {};
    const models = u.models || [];
    const tokens = `${compact(t.input)} in · ${compact(t.cache_read)} cache read · ${compact(t.output)} out`;
    const row = (m, name) => `<tr>
        <td class="pl-cell-name">${name}</td>
        <td class="num">${intFmt.format(m.requests || 0)}</td>
        <td class="num" title="${intFmt.format(m.input || 0)}">${compact(m.input)}</td>
        <td class="num" title="${intFmt.format(m.cache_read || 0)}">${compact(m.cache_read)}</td>
        <td class="num" title="${intFmt.format(m.cache_write || 0)}">${compact(m.cache_write)}</td>
        <td class="num" title="${intFmt.format(m.output || 0)}">${compact(m.output)}</td>
        <td class="num">${money(m.cost_usd)}${m.unpriced ? `<small>${plural(m.unpriced, "request")} unpriced</small>` : ""}</td>
      </tr>`;
    const table = models.length
      ? `<div class="pl-scroll"><table class="uz-table pl-models">
          <thead><tr><th scope="col">Model</th>${USAGE_COLUMNS.map((l) => `<th scope="col" class="num">${l}</th>`).join("")}</tr></thead>
          <tbody>${models.map((m) => row(m, `<span title="${esc(m.model)}">${esc(m.model || "Unknown")}</span>`)).join("")}</tbody>
          ${models.length > 1 ? `<tfoot>${row(t, "Total")}</tfoot>` : ""}
        </table></div>`
      : '<p class="uz-empty">No Fuse usage on this account in this range.</p>';
    return `<section class="pl-block" aria-labelledby="pl-usage-title">
      <div class="pl-block-head"><div><h3 id="pl-usage-title">Usage</h3><p class="uz-sub">What Fuse sent through this account, ${esc(dayLabel(u.start || detail.start))} to ${esc(dayLabel(lastDay(u.end || detail.end)))}</p></div></div>
      <div class="uz-stats pl-usage-stats">
        ${stat("Cost", money(t.cost_usd), t.unpriced ? `${plural(t.unpriced, "request")} unpriced` : "At API prices")}
        ${stat("Requests", intFmt.format(t.requests || 0), t.requests ? `${intFmt.format(t.ok || 0)} succeeded` : "None")}
        ${stat("Tokens", compact(t.tokens), tokens)}
      </div>
      <div class="pl-block-head">
        <h4 id="pl-daily-title">Daily</h4>
        <div class="uz-seg uz-seg-sm" role="group" aria-label="Daily chart shows" data-pl-metrics>
          <button type="button" data-pl-metric="cost" aria-pressed="false">Cost</button>
          <button type="button" data-pl-metric="tokens" aria-pressed="false">Tokens</button>
        </div>
      </div>
      <div class="pl-plot" data-pl-daily></div>
      <h4>Usage by model</h4>
      ${table}
    </section>`;
  }
  function drawDaily() {
    const el = $("[data-pl-daily]");
    if (!el || !detail) return;
    syncPressed("[data-pl-metrics]", "data-pl-metric", state.metric);
    const w = Math.floor(el.clientWidth);
    if (w < 120) return;
    const byDay = new Map(((detail.usage || {}).daily || []).map((d) => [d.day, d]));
    const days = [];
    for (let t = Date.parse(detail.start); t < Date.parse(detail.end); t += DAY * 1000) days.push(new Date(t).toISOString().slice(0, 10));
    const cost = state.metric === "cost";
    const val = (day) => Number((byDay.get(day) || {})[cost ? "cost_usd" : "tokens"]) || 0;
    const max = Math.max(0, ...days.map(val));
    if (!max) {
      el.innerHTML = '<p class="uz-empty">No Fuse usage in this range.</p>';
      return;
    }
    const fmt = cost ? money : compact;
    const topV = niceMax(max);
    const labels = [0, 1, 2].map((i) => fmt((topV * i) / 2));
    const h = 180;
    const top = 8;
    const bottom = 22;
    const right = 4;
    const left = Math.max(...labels.map((l) => l.length)) * 6.4 + 12;
    const plotW = w - left - right;
    const plotH = h - top - bottom;
    const step = plotW / days.length;
    const barW = Math.max(2, Math.min(28, step * 0.66));
    const fill = cssVar(cost ? "--uz-s4" : "--uz-s1");
    let svg = `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-labelledby="pl-daily-title" aria-describedby="pl-usage-title">`;
    labels.forEach((label, i) => {
      const gy = Math.round(top + plotH - (plotH * i) / 2) + 0.5;
      svg += `<line class="grid${i ? "" : " base"}" x1="${left}" x2="${w - right}" y1="${gy}" y2="${gy}"/><text class="axis" x="${left - 8}" y="${gy + 3.5}" text-anchor="end" aria-hidden="true">${esc(label)}</text>`;
    });
    const every = Math.max(1, Math.ceil(days.length / Math.max(2, Math.floor(plotW / 64))));
    days.forEach((day, i) => {
      const d = byDay.get(day) || {};
      const v = val(day);
      const x = left + i * step + (step - barW) / 2;
      if (v) {
        const bh = Math.max(1, (v / topV) * plotH);
        const tip = `${dayLabel(day)}: ${money(d.cost_usd)} · ${compact(d.tokens)} tokens · ${plural(d.requests || 0, "request")}`;
        svg += `<rect x="${x.toFixed(1)}" y="${(top + plotH - bh).toFixed(1)}" width="${barW.toFixed(1)}" height="${bh.toFixed(1)}" rx="2" fill="${fill}"><title>${esc(tip)}</title></rect>`;
      }
      if (i % every === 0) svg += `<text class="axis" x="${(x + barW / 2).toFixed(1)}" y="${h - 6}" text-anchor="middle" aria-hidden="true">${esc(dayLabel(day))}</text>`;
    });
    el.innerHTML = svg + "</svg>";
  }

  /* The provider's own figures beside Fuse's: daily reads from its API in
     one table, every other report (typed in, or read over a longer range)
     in a table of its own. */
  const isDaily = (r) => r.source === "api" && Date.parse(r.end) - Date.parse(r.start) === DAY * 1000;
  // Daily rows opened, by report id: kept across a reload of the detail.
  const openDays = new Set();
  function figure(key, v) {
    if (num(v) === null) return "—";
    if (key === "cost_usd") return money(v);
    return key === "requests" ? intFmt.format(v) : compact(v);
  }
  function deltaText(p) {
    return `<span class="pl-delta${Math.abs(p) >= 5 ? " is-far" : ""}">${p > 0 && Math.round(p) ? "+" : ""}${pct(p)}</span>`;
  }
  function deltaCell(key, d) {
    if (!d || (num(d.reported) === null && num(d.fuse) === null)) return '<td class="num"><span class="uz-quiet">—</span></td>';
    const p = num(d.pct);
    const exact = (v) => (num(v) === null ? "none" : key === "cost_usd" ? money(v) : intFmt.format(v));
    return `<td class="num" title="Provider ${exact(d.reported)}, Fuse ${exact(d.fuse)}">${num(d.reported) === null ? '<span class="uz-quiet">—</span>' : figure(key, d.reported)}<small>Fuse ${figure(key, d.fuse)}${p === null ? "" : " · " + deltaText(p)}</small></td>`;
  }
  // Why a model row has no partner: the provider listed it and Fuse saw none, or the reverse.
  function modelNote(m, key) {
    if (m.matched) return "";
    const reported = key ? num(m[key]?.reported) !== null : METRICS.some(([k]) => num(m[k]?.reported) !== null);
    return reported ? "Fuse saw none" : "not in the report";
  }
  // Fuse's count as a percent of the provider's; null when the provider gave none.
  function through(d) {
    const fuse = num(d?.fuse);
    const reported = num(d?.reported);
    return fuse === null || !reported ? null : (fuse * 100) / reported;
  }
  function percentText(p) {
    if (p === null) return "—";
    if (p > 0 && p < 0.05) return "<0.1%";
    return (p && p < 10 ? p.toFixed(1) : Math.round(p)) + "%";
  }
  function dailySummary(days) {
    const counted = days.filter((r) => through(r.totals?.tokens) !== null);
    if (!counted.length) return "The provider gave no token counts for these days.";
    const fuse = counted.reduce((s, r) => s + num(r.totals.tokens.fuse), 0);
    const reported = counted.reduce((s, r) => s + num(r.totals.tokens.reported), 0);
    const p = (fuse * 100) / reported;
    let span = counted.length === days.length ? `Over these ${plural(days.length, "day")}` : `Over the ${plural(counted.length, "day")} the provider counted`;
    if (days.length === 1) span = `On ${dayLabel(days[0].start)}`;
    if (p > 105) return `${span}, Fuse counted ${percentText(p - 100)} more tokens than the provider.`;
    return `${span}, ${percentText(p)} of the tokens the provider counted went through Fuse.`;
  }
  function dayRow(r) {
    const t = r.totals || {};
    const p = through(t.tokens);
    const flag = p === null ? "" : p < 95 ? "used elsewhere" : p > 105 ? "Fuse counted more" : "";
    const open = openDays.has(r.id);
    const models = (r.models || [])
      .map((m) => {
        const d = m.tokens || {};
        const note = modelNote(m, "tokens");
        return `<tr><th scope="row" class="pl-cell-name"><span title="${esc(m.model)}">${esc(m.model)}</span>${note ? `<small>${note}</small>` : ""}</th>
          <td class="num">${figure("tokens", d.reported)}</td>
          <td class="num">${figure("tokens", d.fuse)}</td>
          <td class="num">${num(d.pct) === null ? '<span class="uz-quiet">—</span>' : deltaText(num(d.pct))}</td></tr>`;
      })
      .join("");
    return `<tr class="uz-row pl-day${open ? " is-open" : ""}">
        <th scope="row"><button type="button" class="uz-row-toggle" data-pl-day="${r.id}" aria-expanded="${open}" aria-controls="pl-day-${r.id}">
          <svg class="uz-chev" viewBox="0 0 12 12" aria-hidden="true"><path d="M4.5 2.5 8 6l-3.5 3.5" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg>
          ${esc(dayLabel(r.start))}</button></th>
        ${deltaCell("requests", t.requests)}
        ${deltaCell("tokens", t.tokens)}
        <td class="num"><span class="${flag ? "pl-flag" : ""}">${percentText(p)}</span>${flag ? `<small>${flag}</small>` : ""}</td>
      </tr>
      <tr class="pl-day-models" id="pl-day-${r.id}"${open ? "" : " hidden"}><td colspan="4"><div class="pl-day-body">
        ${models
          ? `<table class="uz-table"><thead><tr><th scope="col">Model</th><th scope="col" class="num">Provider tokens</th><th scope="col" class="num">Fuse tokens</th><th scope="col" class="num">Delta</th></tr></thead><tbody>${models}</tbody></table>`
          : '<p class="uz-quiet">No figures per model for this day.</p>'}
      </div></td></tr>`;
  }
  function dailyCheck(days) {
    return `<article class="pl-report" aria-labelledby="pl-days-title">
      <div class="pl-report-head"><h4 id="pl-days-title">Daily check</h4><span class="uz-badge">From the provider</span></div>
      <p class="pl-summary">${esc(dailySummary(days))}</p>
      <div class="pl-scroll"><table class="uz-table pl-compare pl-days">
        <thead><tr><th scope="col">Day (UTC)</th><th scope="col" class="num">Requests</th><th scope="col" class="num">Tokens</th><th scope="col" class="num">Through Fuse</th></tr></thead>
        <tbody>${days.map(dayRow).join("")}</tbody>
      </table></div>
    </article>`;
  }
  function reportHtml(r, canEdit) {
    const rows = [{ name: "Totals", cells: r.totals, note: "" }].concat((r.models || []).map((m) => ({ name: m.model, cells: m, note: modelNote(m) })));
    // Only the figures the provider gave: an API read gives a few, a typed-in report what was typed.
    const shown = METRICS.filter(([k]) => rows.some((row) => num(row.cells[k]?.reported) !== null));
    const body = rows
      .map((row) => `<tr${row.name === "Totals" ? ' class="pl-total"' : ""}><th scope="row" class="pl-cell-name"><span title="${esc(row.name)}">${esc(row.name)}</span>${row.note ? `<small>${esc(row.note)}</small>` : ""}</th>${shown.map(([k]) => deltaCell(k, row.cells[k])).join("")}</tr>`)
      .join("");
    const range = `${dayLabel(r.start)} – ${dayLabel(lastDay(r.end))}`;
    return `<article class="pl-report" aria-label="${esc(`Provider figures ${range}`)}">
      <div class="pl-report-head">
        <h4>${esc(range)}</h4>
        <span class="uz-badge">${r.source === "api" ? "From the provider" : "Typed in"}</span>
        <span class="uz-sub">added ${esc(when(r.created_at, { month: "short", day: "numeric" }))}</span>
        ${canEdit ? `<button type="button" class="btn ghost sm" data-pl-delete-report="${r.id}">Delete</button>` : ""}
      </div>
      <p class="pl-msg" role="alert" data-pl-msg></p>
      ${shown.length
        ? `<div class="pl-scroll"><table class="uz-table pl-compare">
            <thead><tr><th scope="col">Model</th>${shown.map(([, l]) => `<th scope="col" class="num">${l}</th>`).join("")}</tr></thead>
            <tbody>${body}</tbody>
          </table></div>`
        : '<p class="uz-quiet">This report has no figures.</p>'}
    </article>`;
  }
  function figuresGrid() {
    return `<div class="pl-fig-grid">${METRICS.map(([k, l]) => `<label>${l}<input type="number" name="${k}" min="0" step="any" inputmode="decimal"></label>`).join("")}</div>`;
  }
  function modelRow(name = "") {
    return `<fieldset class="pl-fig" data-pl-fig="model"><legend class="visually-hidden">Model figures</legend>
      <div class="pl-fig-model"><label>Model<input type="text" name="model" value="${esc(name)}" autocomplete="off"></label><button type="button" class="btn ghost sm" data-pl-remove>Remove</button></div>
      ${figuresGrid()}
    </fieldset>`;
  }
  function reportForm() {
    const names = ((detail.usage || {}).models || []).slice(0, 4).map((m) => m.model);
    return `<form class="pl-report-form" data-pl-report aria-labelledby="pl-report-title">
      <h4 id="pl-report-title">Add provider figures</h4>
      <p class="uz-sub">Copy them from the provider's usage page for the same days. Leave out what it does not show.</p>
      <p class="pl-hint">Input is input without cache reads; Prompt is all input, cache reads included; Tokens is the total.</p>
      <div class="pl-dates">
        <label>From<input type="date" name="start" value="${esc(detail.start.slice(0, 10))}" required></label>
        <label>To<input type="date" name="end" value="${esc(lastDay(detail.end))}" required></label>
      </div>
      <fieldset class="pl-fig" data-pl-fig="totals"><legend>Totals</legend>${figuresGrid()}</fieldset>
      <div class="pl-fig-models" data-pl-models>${(names.length ? names : [""]).map((n) => modelRow(n)).join("")}</div>
      <div class="pl-actions"><button type="button" class="btn ghost sm" data-pl-add-model>Add model</button></div>
      <p class="pl-msg" role="alert" data-pl-msg></p>
      <div class="pl-actions"><button type="submit" class="btn sm">Save figures</button></div>
    </form>`;
  }
  function compareBlock(canEdit) {
    const reports = detail.reports || [];
    const days = reports.filter(isDaily).sort((a, b) => Date.parse(b.start) - Date.parse(a.start));
    const others = reports.filter((r) => !isDaily(r));
    const fetchable = canEdit && detail.fetchable;
    const done = state.fetched;
    state.fetched = "";
    let body = '<p class="uz-note">Each cell is the provider\'s figure, then Fuse\'s and how far Fuse is off. Gaps of 5% or more are marked.</p>';
    if (days.length) body += dailyCheck(days);
    body += others.map((r) => reportHtml(r, canEdit)).join("");
    if (!reports.length) {
      body = `<p class="uz-empty">No provider figures yet. ${fetchable ? "Fetch them from the provider, or add them by hand." : "Add them to check Fuse's counts against the provider's."}</p>`;
    }
    return `<section class="pl-block" aria-labelledby="pl-compare-title">
      <div class="pl-block-head">
        <div><h3 id="pl-compare-title">Compare with the provider</h3><p class="uz-sub">The provider's usage page next to Fuse's count for the same days</p></div>
        ${fetchable ? '<div class="pl-actions"><button type="button" class="btn ghost sm" data-pl-fetch>Fetch from the provider</button></div>' : ""}
      </div>
      <p class="pl-msg" role="alert" data-pl-fetch-msg></p>
      <p class="pl-done" role="status">${esc(done || "")}</p>
      ${body}
      ${canEdit ? reportForm() : ""}
    </section>`;
  }
  // Reads the provider's figures for the From/To days shown above, saved as a report.
  async function fetchReport(btn) {
    const msg = $("[data-pl-fetch-msg]");
    const dates = $("[data-pl-dates]");
    const start = dates.elements.namedItem("start").value || detail.start.slice(0, 10);
    const end = dates.elements.namedItem("end").value || lastDay(detail.end);
    msg.textContent = "";
    if (start > end) {
      msg.textContent = "Pick a start day on or before the end day.";
      return;
    }
    btn.disabled = true;
    btn.textContent = "Reading…";
    try {
      await post(`/plans/account/${state.account}/reports/fetch`, { start, end }, "Could not read the provider. Try again.");
      state.fetched = `Read the provider's figures for ${dayLabel(start)} to ${dayLabel(end)}.`;
      await loadDetail();
      $("[data-pl-fetch]")?.focus({ preventScroll: true });
    } catch (err) {
      msg.textContent = err.message;
      btn.disabled = false;
      btn.textContent = "Fetch from the provider";
    }
  }
  function reportBody(form) {
    const figures = (box) =>
      Object.fromEntries(
        METRICS.map(([k]) => {
          const v = box.querySelector(`[name="${k}"]`).value.trim();
          return [k, v === "" ? "" : Number(v)];
        })
      );
    return {
      start: form.elements.namedItem("start").value,
      end: form.elements.namedItem("end").value,
      totals: figures(form.querySelector('[data-pl-fig="totals"]')),
      models: [...form.querySelectorAll('[data-pl-fig="model"]')]
        .map((box) => ({ model: box.querySelector('[name="model"]').value.trim(), ...figures(box) }))
        .filter((m) => m.model && METRICS.some(([k]) => m[k] !== "")),
    };
  }
  async function saveReport(form) {
    const msg = form.querySelector("[data-pl-msg]");
    const btn = form.querySelector('[type="submit"]');
    const body = reportBody(form);
    msg.textContent = "";
    if (!body.start || !body.end || body.start > body.end) {
      msg.textContent = "Pick a start day on or before the end day.";
      return;
    }
    if (!METRICS.some(([k]) => body.totals[k] !== "") && !body.models.length) {
      msg.textContent = "Enter at least one figure.";
      return;
    }
    btn.disabled = true;
    try {
      await post(`/plans/account/${state.account}/reports`, body);
      await loadDetail();
      $("#pl-compare-title")?.scrollIntoView({ block: "start", behavior: reduced() ? "auto" : "smooth" });
    } catch (err) {
      msg.textContent = err.message;
      btn.disabled = false;
    }
  }
  async function deleteReport(btn) {
    const ok = await window.fuseConfirm("Delete these provider figures?", { confirmLabel: "Delete", danger: true });
    if (!ok) return;
    const msg = btn.closest(".pl-report").querySelector("[data-pl-msg]");
    msg.textContent = "";
    btn.disabled = true;
    try {
      await post(`/plans/account/${state.account}/reports/${btn.dataset.plDeleteReport}/delete`, {});
      await loadDetail();
    } catch (err) {
      msg.textContent = err.message;
      btn.disabled = false;
    }
  }

  /* —— Loading —— */
  function paint() {
    renderCaption();
    renderStats();
    renderTiers();
    renderLadders();
    renderCards();
    const box = $("[data-pl-detail]");
    if (state.account && !editable(accountById(state.account))) {
      state.account = 0;
      detail = null;
      box.hidden = true;
      box.innerHTML = "";
      syncUrl();
    } else if (state.account && box.hidden) openDetail(state.account, false);
  }
  function fail() {
    data = null;
    const msg = '<p class="uz-empty">Plans could not be loaded. Try again shortly.</p>';
    $("[data-plans-status]").textContent = "Plans could not be loaded.";
    $("[data-pl-stats]").hidden = true;
    ["[data-pl-tiers]", "[data-pl-ladders]", "[data-pl-cards]"].forEach((s) => ($(s).innerHTML = msg));
  }
  async function load() {
    syncPressed("[data-pl-range]", "data-days", state.days);
    syncUrl();
    if (controller) controller.abort();
    const own = (controller = new AbortController());
    root.classList.add("is-loading");
    try {
      const r = await fetch(`/plans.json?days=${state.days}`, { signal: own.signal });
      if (r.status === 401) {
        location.assign("/login");
        return;
      }
      if (!r.ok) throw new Error("plans");
      const fresh = await r.json();
      if (own !== controller) return;
      data = fresh;
      $("[data-pl-stats]").hidden = false;
      paint();
    } catch (err) {
      if (err.name !== "AbortError") fail();
    } finally {
      if (own === controller) root.classList.remove("is-loading");
    }
  }

  root.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b || !root.contains(b)) return;
    const ds = b.dataset;
    if (ds.days) {
      if (Number(ds.days) === state.days) return;
      state.days = Number(ds.days);
      load();
    } else if (ds.plVpd) {
      state.vpd = ds.plVpd;
      renderTiers();
      $(`[data-pl-vpd="${state.vpd}"]`)?.focus();
    } else if (ds.plOpen) {
      const id = Number(ds.plOpen);
      id === state.account ? closeDetail() : openDetail(id);
    } else if (ds.plEdit) toggleEdit(Number(ds.plEdit));
    else if (ds.plCancel) toggleEdit(Number(ds.plCancel), false);
    else if ("plClose" in ds) closeDetail();
    else if (ds.plMetric) {
      state.metric = ds.plMetric;
      drawDaily();
    } else if ("plMoreCycles" in ds) {
      state.allCycles = !state.allCycles;
      $("[data-pl-cycles]").innerHTML = cyclesTable();
      $("[data-pl-more-cycles]")?.focus();
    } else if ("plAddModel" in ds) {
      const list = $("[data-pl-models]");
      list.insertAdjacentHTML("beforeend", modelRow());
      list.lastElementChild.querySelector('[name="model"]').focus();
    } else if ("plRemove" in ds) {
      b.closest("[data-pl-fig]").remove();
      $("[data-pl-add-model]")?.focus();
    } else if (ds.plDeleteReport) deleteReport(b);
    else if ("plFetch" in ds) fetchReport(b);
    else if (ds.plDay) {
      const id = Number(ds.plDay);
      const open = !openDays.has(id);
      open ? openDays.add(id) : openDays.delete(id);
      b.setAttribute("aria-expanded", open ? "true" : "false");
      b.closest("tr").classList.toggle("is-open", open);
      root.querySelector(`#pl-day-${id}`).hidden = !open;
    }
  });
  root.addEventListener("submit", (e) => {
    const form = e.target;
    e.preventDefault();
    if (form.matches("[data-pl-form]")) savePlan(form);
    else if (form.matches("[data-pl-report]")) saveReport(form);
    else if (form.matches("[data-pl-dates]")) {
      state.start = form.elements.namedItem("start").value;
      state.end = form.elements.namedItem("end").value;
      state.allCycles = false;
      syncUrl();
      loadDetail();
    }
  });

  if (typeof ResizeObserver !== "undefined") {
    let t = 0;
    let width = 0;
    new ResizeObserver(() => {
      if (root.clientWidth === width) return;
      width = root.clientWidth;
      clearTimeout(t);
      t = setTimeout(() => {
        if (!detail) return;
        drawQuota();
        drawDaily();
      }, 100);
    }).observe(root);
  }
  load();
})();
