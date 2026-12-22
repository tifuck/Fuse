/* Plans page (/plans): compare subscription plans by price bracket or by
   provider with per-group scales, plus a separate Accounts tab for live quota
   meters, plan settings, and per-account detail (/plans/account/<id>). Built
   on usage.css (.uz tokens, panels, tables, segmented controls). Relies on
   escapeText() and csrfToken() from app.js. */
(() => {
  const root = document.querySelector("[data-plans]");
  if (!root) return;

  const $ = (sel) => root.querySelector(sel);
  const esc = (s) => escapeText(s == null ? "" : String(s));
  const compactFmt = new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 });
  const intFmt = new Intl.NumberFormat();
  const moneyFmt = new Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  // Matches /usage so each provider keeps one colour across pages.
  const PROVIDER_ORDER = ["zai", "claude", "antigravity", "grok", "chatgpt", "openrouter", "mimo", "kimi", "llama", "devin", "cursor", "ollama", "explabs", "nanogpt", "refuseless", "openai"];
  const PALETTE = ["--uz-s1", "--uz-s2", "--uz-s3", "--uz-s4", "--uz-s5", "--uz-s6", "--uz-s7", "--uz-s8", "--uz-s9", "--uz-s10"];
  const WINDOW_COLORS = ["--uz-s1", "--uz-s3", "--uz-s6", "--uz-s5", "--uz-s7", "--uz-s8"];
  const RANGES = [7, 30, 90, 180];
  const VIEW_ORDER = ["5h", "1d", "7d", "30d", "plan"];
  const MIXED_BILLING = ["nanogpt", "opencode_go", "lyber"];
  const PRICE_POINTS = [5, 10, 20, 50, 100, 200, 300, 500];
  const TOKEN_KEYS = ["input", "cache_read", "cache_write", "output"];
  const REASONS = {
    ledger: "some usage could not be attributed",
    mixed: "paid and included usage may overlap",
    missing: "not all limits measured",
    coverage: "gaps in quota measurements",
    uncertain: "some quota use is unexplained",
    sparse: "too few reliable samples",
    variable: "usage varies across cycles",
    near: "another limit may apply",
    mix: "model rates are hard to separate",
  };
  const METRICS = [["requests", "Requests"], ["input", "Input"], ["prompt", "Prompt"], ["cache_read", "Cache read"], ["cache_write", "Cache write"], ["output", "Output"], ["tokens", "Tokens"], ["cost_usd", "Cost"]];
  const USAGE_COLUMNS = ["Requests", "Input", "Cache read", "Cache write", "Output", "API value"];
  const PERIODS = [[1, "Monthly"], [3, "Every 3 months"], [6, "Every 6 months"], [12, "Yearly"]];
  const CYCLES_PREVIEW = 10;
  const DAY = 86400;
  const SHORT = { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZone: "UTC" };
  const DATE = { month: "short", day: "numeric", year: "numeric" };
  const admin = root.dataset.admin === "1";
  const reduced = () => matchMedia("(prefers-reduced-motion: reduce)").matches;

  const params = new URLSearchParams(location.search);
  const isDay = (s) => /^\d{4}-\d{2}-\d{2}$/.test(s || "");
  const initialAccount = Number(params.get("account")) || 0;
  const state = {
    tab: params.get("tab") === "accounts" || initialAccount ? "accounts" : params.get("tab") === "history" ? "history" : "compare",
    allHistory: params.get("tab") === "history" && [null, "0", "all"].includes(params.get("range") ?? params.get("days")),
    model: params.get("model") || "",
    meters: new Map(),
    models: new Map(),
    byAccount: new Set(),
    days: [params.get("range"), params.get("days")].map(Number).find((d) => RANGES.includes(d)) || 30,
    group: params.get("group") === "provider" ? "provider" : "price",
    unit: params.get("unit") === "tokens" ? "tokens" : "usd",
    expanded: new Set(),
    account: initialAccount,
    start: isDay(params.get("start")) ? params.get("start") : "",
    end: isDay(params.get("end")) ? params.get("end") : "",
    metric: "cost",
    editing: 0,
    allCycles: false,
    fetched: "",
  };
  let data = null;
  let detail = null;
  let controller = null;
  let detailController = null;
  let historyData = null;
  let historyController = null;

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
  // Whole dollars from $100 up; crisp for summary numbers.
  function dollars(v) {
    const n = num(v);
    return n !== null && Math.abs(n) >= 100 ? (n < 0 ? "-$" : "$") + intFmt.format(Math.round(Math.abs(n))) : money(v);
  }
  function priceShort(v) {
    const n = num(v);
    if (n === null) return "—";
    return Number.isInteger(Math.round(n * 100) / 100) ? (n < 0 ? "-$" : "$") + intFmt.format(Math.abs(n)) : money(n);
  }
  function perMonth(v) {
    const n = num(v);
    return n === null ? "—" : priceShort(n) + "/mo";
  }
  function compact(v) {
    const n = num(v);
    return n === null ? "—" : compactFmt.format(n);
  }
  function pct(v) {
    const n = num(v);
    return n === null ? "—" : Math.round(n) + "%";
  }
  function share(v) {
    const n = num(v);
    if (n === null) return "—";
    return n > 0 && n < 0.005 ? "<1%" : Math.round(n * 100) + "%";
  }
  function ratioText(r) {
    const n = num(r);
    if (n === null) return "—";
    if (n > 0 && n < 0.05) return "<0.05×";
    return `${Number(n.toFixed(n >= 10 ? 0 : 1))}×`;
  }
  function plural(n, word) {
    return `${intFmt.format(n)} ${word}${n === 1 ? "" : "s"}`;
  }
  function tokenTotal(t) {
    return t ? TOKEN_KEYS.reduce((s, k) => s + (num(t[k]) || 0), 0) : null;
  }
  function tokenBreakdown(t) {
    t = t || {};
    return [
      t.input ? `${compact(t.input)} in` : "",
      t.cache_read ? `${compact(t.cache_read)} cache read` : "",
      t.cache_write ? `${compact(t.cache_write)} cache write` : "",
      t.output ? `${compact(t.output)} out` : "",
    ].filter(Boolean).join(" · ");
  }
  function when(value, opts) {
    const d = new Date(typeof value === "number" ? value * 1000 : value);
    return Number.isNaN(d.getTime()) ? "" : d.toLocaleString([], opts);
  }
  function dayLabel(day) {
    return new Date(String(day).slice(0, 10) + "T00:00:00Z").toLocaleDateString([], { month: "short", day: "numeric", timeZone: "UTC" });
  }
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
    <header class="pl-bar">
      <div class="pl-tabs" role="tablist" aria-label="Plans sections" data-pl-tabs>
        <button type="button" role="tab" id="pl-tab-compare" aria-controls="pl-view-compare" data-pl-tab="compare" aria-selected="true" class="on">Compare <span class="pl-tab-count" data-pl-count hidden></span></button>
        <button type="button" role="tab" id="pl-tab-history" aria-controls="pl-view-history" data-pl-tab="history" aria-selected="false">History</button>
        <button type="button" role="tab" id="pl-tab-accounts" aria-controls="pl-view-accounts" data-pl-tab="accounts" aria-selected="false">Accounts <span class="pl-tab-count" data-pl-acct-count hidden></span></button>
      </div>
      <div class="uz-seg pl-range" role="group" aria-label="Measure over" data-pl-range>
        ${RANGES.map((d) => `<button type="button" data-days="${d}" aria-pressed="false" title="Quota cycles of the last ${d} days">${d}d</button>`).join("")}
        <button type="button" data-days="0" aria-pressed="false" title="All retained history" hidden>All</button>
      </div>
    </header>
    <div class="pl-tools">
      <p class="pl-status" data-plans-status aria-live="polite">Loading plans…</p>
      <select aria-label="Compare on one model" data-pl-model hidden></select>
      <div class="uz-seg" role="group" aria-label="Group plans" data-pl-groups>
        <button type="button" data-pl-group="price" aria-pressed="true" class="on">By price</button>
        <button type="button" data-pl-group="provider" aria-pressed="false">By provider</button>
      </div>
      <div class="uz-seg" role="group" aria-label="Units" data-pl-units>
        <button type="button" data-pl-unit="usd" aria-pressed="true" class="on" title="API-equivalent value">API $</button>
        <button type="button" data-pl-unit="tokens" aria-pressed="false" title="Total tokens (input, cache, output)">Tokens</button>
      </div>
    </div>
    <div data-pl-changes hidden></div>
    <div class="pl-view" id="pl-view-compare" role="tabpanel" aria-labelledby="pl-tab-compare" data-pl-view="compare"></div>
    <div class="pl-view" id="pl-view-history" role="tabpanel" aria-labelledby="pl-tab-history" data-pl-view="history" hidden></div>
    <div class="pl-view" id="pl-view-accounts" role="tabpanel" aria-labelledby="pl-tab-accounts" data-pl-view="accounts" hidden>
      <section class="uz-panel pl-accounts" aria-labelledby="pl-accounts-title">
        <h2 id="pl-accounts-title" class="visually-hidden">Account overview</h2>
        <dl class="pl-sum" data-pl-sum></dl>
      </section>
      <div class="pl-acct-groups" data-pl-accounts></div>
      <section class="pl-detail" id="pl-detail" data-pl-detail aria-labelledby="pl-detail-title" hidden></section>
    </div>`;

  function syncPressed(group, attr, value) {
    root.querySelectorAll(`${group} [${attr}]`).forEach((b) => {
      const on = b.getAttribute(attr) === String(value);
      b.classList.toggle("on", on);
      const tab = b.getAttribute("role") === "tab";
      if (tab) b.tabIndex = on ? 0 : -1;
      b.setAttribute(tab ? "aria-selected" : "aria-pressed", on ? "true" : "false");
    });
  }
  function syncUrl() {
    const q = new URLSearchParams(location.search);
    q.delete("compare");
    state.tab === "compare" ? q.delete("tab") : q.set("tab", state.tab);
    state.days === 30 && state.tab !== "history" ? q.delete("days") : q.set("days", state.days);
    state.group === "price" ? q.delete("group") : q.set("group", state.group);
    state.unit === "usd" ? q.delete("unit") : q.set("unit", state.unit);
    q.delete("range");
    if (state.tab === "history" && state.allHistory) q.delete("days");
    state.model ? q.set("model", state.model) : q.delete("model");
    state.account && state.tab === "accounts" ? q.set("account", state.account) : q.delete("account");
    q.has("account") && state.start ? q.set("start", state.start) : q.delete("start");
    q.has("account") && state.end ? q.set("end", state.end) : q.delete("end");
    history.replaceState(null, "", location.pathname + (q.toString() ? "?" + q : "") + location.hash);
  }
  function stat(label, value, sub) {
    return `<div class="uz-stat"><p class="uz-stat-top"><span>${esc(label)}</span></p><p class="uz-stat-value">${value}</p><p class="uz-stat-sub">${esc(sub)}</p></div>`;
  }

  /* —— Plan metrics —— */
  function measuredTiers() {
    return (data.tiers || []).filter((t) => Object.keys(t.by_window || {}).length);
  }
  // Reported names that mean no subscription: nothing to compare.
  const NO_PLAN = new Set(["free", "pay as you go"]);
  function waitingPlans() {
    const measured = new Set(measuredTiers().map((t) => t.plan_id));
    const out = [];
    (data.accounts || []).forEach((a) => {
      const id = a.plan.plan_id;
      if (!id) {
        // Its provider named no plan Fuse knows: the owner picks it under Accounts.
        if (NO_PLAN.has(a.plan.detected) || !(data.catalog || []).some((c) => c.provider === a.provider)) return;
        out.push({ plan_id: `account-${a.id}`, provider: a.provider, provider_label: a.provider_label, label: "plan not set", monthly_usd: null, confirmed: true, waiting: true, unset: true });
        return;
      }
      if (measured.has(id) || out.some((t) => t.plan_id === id)) return;
      const c = (data.catalog || []).find((x) => x.id === id);
      out.push({ plan_id: id, provider: a.provider, provider_label: a.provider_label, label: c ? c.label : a.plan.label, monthly_usd: c ? c.monthly_usd : null, confirmed: c ? c.confirmed : true, waiting: true });
    });
    return out;
  }
  function planName(t) {
    return t.provider_label.endsWith(` ${t.label}`) ? t.provider_label : `${t.provider_label} ${t.label}`;
  }
  function pricePoint(usd) {
    const n = num(usd);
    if (!n || n <= 0) return null;
    const off = (p) => Math.abs(Math.log(p / n));
    return PRICE_POINTS.reduce((best, p) => (off(p) < off(best) ? p : best));
  }
  function byPrice(a, b) {
    return (num(a.monthly_usd) ?? Infinity) - (num(b.monthly_usd) ?? Infinity) || planName(a).localeCompare(planName(b));
  }
  function windowKeys(t) {
    const keys = Object.keys(t.selected?.windows || t.by_window || {});
    const at = (k) => (VIEW_ORDER.includes(k) ? VIEW_ORDER.indexOf(k) : VIEW_ORDER.length);
    // A model meter can already bind its parent window. Keep both raw rates in the drawer.
    return keys.filter((k) => !t.selected || !k.startsWith("m:") || !keys.some((other) =>
      !other.startsWith("m:") && t.windows[k]?.span && t.windows[k].span === t.windows[other]?.span
      && usable(t.selected, k) === usable(t.selected, other)
    )).sort((a, b) => at(a) - at(b) || a.localeCompare(b));
  }
  function measure(t, what) {
    const tokens = state.unit === "tokens";
    if (what === "month") return t.selected ? modelMonth(t.selected) : tokens ? tokenTotal(t.possible_tokens) : num(t.possible_usd);
    if (what === "per1") {
      const m = measure(t, "month");
      return m !== null && num(t.monthly_usd) > 0 ? m / t.monthly_usd : null;
    }
    if (t.selected) return usable(t.selected, what);
    const w = (t.by_window || {})[what];
    return w ? (tokens ? tokenTotal(w.tokens) : num(w.usd)) : null;
  }
  function measureText(v, what) {
    if (v === null) return "—";
    if (state.unit === "tokens") return compact(v);
    return what === "per1" ? ratioText(v) : dollars(v);
  }
  function rough(t, what, model = t.selected) {
    if (t.historical || t.measured_through || MIXED_BILLING.includes(t.provider)) return true;
    if (what === "month") return t.limited || (model || t).confidence !== "high";
    const w = (model?.windows || t.by_window)?.[what];
    return w?.confidence !== "high" || w.limited || w.rolling;
  }
  function estimateStatus(t) {
    const grade = (t.selected || t).confidence;
    const reasons = t.selected ? (t.selected.reasons || []) : (t.reasons || []);
    const reason = Object.keys(REASONS).find((key) => reasons.includes(key)
      || (["mixed", "missing", "coverage"].includes(key) && t.reasons?.includes(key)));
    const label = grade === "high" && reason ? "Partial estimate" : `${capitalize(grade)} confidence`;
    return reason ? `${label}: ${REASONS[reason]}` : label;
  }
  function groupScaleTop(rows) {
    const values = rows.map((t) => measure(t, "month") || 0);
    const prices = state.unit === "usd" ? rows.map((t) => num(t.monthly_usd) || 0) : [];
    return Math.max(0, ...values, ...prices);
  }
  function barHtml(t, v, top) {
    const w = !v || !top ? 0 : Math.min(100, (v / top) * 100);
    const price = state.unit === "usd" ? num(t.monthly_usd) : null;
    const tick = price !== null && top
      ? `<i class="pl-tick" style="left:${Math.min(100, (price / top) * 100).toFixed(2)}%" title="Monthly list price (${priceShort(price)}/mo)"></i>`
      : "";
    return `<span class="pl-track" aria-hidden="true"><span class="pl-fill" style="width:${w.toFixed(2)}%;background-color:${providerColor(t.provider)}"></span>${tick}</span>`;
  }
  function shortWindowName(k, label) {
    if (k === "5h") return "5h";
    if (k === "7d") return "7d";
    if (k === "1d") return "1d";
    if (k === "30d") return "30d";
    return label || k;
  }

  /* —— Compare view —— */
  function syncTabs() {
    const hasAccounts = !data || data.accounts.length > 0 || admin;
    const historical = state.tab === "history";
    const countEl = $("[data-pl-acct-count]");
    if (!hasAccounts && state.tab === "accounts") state.tab = "compare";
    $('[data-pl-tab="accounts"]').hidden = !hasAccounts;
    if (data) {
      const n = data.accounts.length;
      countEl.textContent = String(n);
      countEl.hidden = !n;
    }
    syncPressed("[data-pl-tabs]", "data-pl-tab", state.tab);
    root.querySelectorAll("[data-pl-view]").forEach((el) => { el.hidden = el.dataset.plView !== state.tab; });
    $(".pl-tools").hidden = state.tab === "accounts" && Boolean(data);
    $("[data-pl-groups]").hidden = state.tab === "accounts";
    $("[data-pl-units]").hidden = state.tab === "accounts";
    $('[data-days="0"]').hidden = !historical;
    $("[data-pl-model]").hidden = state.tab !== "compare" || !$("[data-pl-model]").options.length;
    syncPressed("[data-pl-range]", "data-days", historical && state.allHistory ? 0 : state.days);
    if (data) renderCaption();
  }

  function renderCaption() {
    const nPlans = measuredTiers().length;
    $("[data-pl-count]").textContent = String(nPlans);
    $("[data-pl-count]").hidden = !nPlans;
    const unit = state.unit === "usd" ? "API value" : "Tokens";
    $("[data-plans-status]").textContent = state.tab === "history" ? unit + " per full window · UTC" : unit + " at full use · est. per month";
  }

  function renderChanges() {
    const el = $("[data-pl-changes]");
    const entries = data.accounts.flatMap((a) => (a.changes || []).map((e) => ({ a, e })))
      .sort((x, y) => y.e.recorded - x.e.recorded);
    el.hidden = !data.accounts.length;
    const open = el.querySelector("details")?.open;
    el.classList.toggle("is-empty", !entries.length);
    if (entries.length) $(".pl-tools").after(el);
    else root.append(el);
    if (!entries.length) {
      el.innerHTML = `<details class="uz-panel pl-changes"${open ? " open" : ""}>
        <summary>Capacity changes <span>No confirmed shifts</span></summary>
        <p class="pl-note">Fuse logs a change here when both API value and tokens per full window shift by at least 15% for comparable work on one account. It needs a stable baseline and at least 24 hours of new evidence. Sparse or changing workloads may not qualify.</p>
        <p class="pl-note">Detection is off for mixed billing on NanoGPT, OpenCode Go and Lyber. This log does not send push notifications.</p>
      </details>`;
      return;
    }
    const date = (t) => esc(when(t, { year: "numeric", month: "short", day: "numeric" }));
    const change = (e) => `<b class="${e.percent > 0 ? "pl-done" : "pl-flag"}">${e.percent > 0 ? "+" : "−"}${Math.abs(e.percent)}%</b>`;
    const burn = (e) => {
      const rate = (e.tokens[0] / e.tokens[1] - 1) * 100;
      return `Quota used ${Math.abs(rate).toFixed(1)}% ${rate > 0 ? "faster" : "slower"} for the same tokens`;
    };
    const [{ a, e }] = entries;
    el.innerHTML = `<details class="uz-panel pl-changes"${open ? " open" : ""}>
      <summary>Capacity changes <span>${entries.length}</span><span>${esc(a.provider_label)} ${esc(e.plan)} · ${esc(e.label)} ${change(e)} · ${date(e.recorded)}</span></summary>
      <p class="pl-note">All dates. Estimates for individual accounts, not announced plan changes. Both API value and tokens per full window shifted at least 15% for comparable usage over at least 24 hours.</p>
      <ol>${entries.map(({ a, e }) => `<li>
        <div><strong>${esc(a.provider_label)} ${esc(e.plan)} · ${esc(e.label)}</strong> ${change(e)}<br>${esc(a.name)}</div>
        <div>${money(e.usd[0])} → ${money(e.usd[1])} per window<br>${compact(e.tokens[0])} → ${compact(e.tokens[1])} tokens<br>${burn(e)}</div>
        <div>Logged ${date(e.recorded)}<br>${plural(e.baseline, "sample")} before · ${e.samples} after (${plural(e.requests, "request")})</div>
      </li>`).join("")}</ol>
    </details>`;
  }

  const modelMonth = (m) => num(state.unit === "tokens" ? m.possible_tokens : m.possible_usd);
  function monthModels(t) {
    return (t.models || []).filter((m) => modelMonth(m));
  }
  // One model buys more of the same quota than another: say so when it matters.
  function modelRange(t) {
    const values = monthModels(t).map(modelMonth);
    const low = Math.min(...values), high = Math.max(...values);
    return values.length > 1 && high >= low * 1.15 ? `${measureText(low, "month")}–${measureText(high, "month")} by model` : "";
  }
  function stepUpNote(base, t) {
    if (!t.selected || !base?.selected || t.selected.model !== base.selected.model || !(t.monthly_usd > base.monthly_usd && base.monthly_usd > 0)) return "";
    if ([base, t].some((p) => !p.confirmed || rough(p, "month") || p.confidence !== "high" || !modelMonth(p.selected))) return "";
    return `${t.selected.model}: ${ratioText(modelMonth(t.selected) / modelMonth(base.selected))} the estimated volume of ${base.label} for ${ratioText(t.monthly_usd / base.monthly_usd)} the list price`;
  }

  const capped = (m) => m.share > 0 && m.share < 1;
  function usable(m, k) {
    const w = m.windows[k];
    if (!w) return null;
    const key = `usable_${state.unit}`;
    // Old responses only have 100% extrapolations. Don't present one as a capped allowance.
    if (key in w) return num(w[key]);
    return capped(m) ? null : num(w[state.unit]);
  }
  function modelTable(t) {
    const models = t.models || [];
    if (!models.length) return '<p class="pl-note">No individual model estimate from accounts visible to you.</p>';
    const cols = [...new Set(models.flatMap((m) => Object.keys(m.windows)))];
    const label = (k) => shortWindowName(k, models.find((m) => m.windows[k]).windows[k].label);
    function cell(title, value, approximate, raw = null) {
      const prefix = approximate ? "≈" : "";
      const estimate = value === null ? "—" : prefix + measureText(value, "month");
      const full = raw !== null && raw !== value ? `<small>${prefix}${measureText(raw, "month")} at 100%</small>` : "";
      return `<td class="num" data-label="${esc(title)}">${estimate}${full}</td>`;
    }
    return `<div class="pl-scroll pl-by-model" role="region" aria-label="Usable estimates by model" tabindex="0"><table class="uz-table">
      <thead><tr><th scope="col">One model · usable</th>${cols.map((k) => `<th scope="col" class="num">${esc(label(k))}</th>`).join("")}<th scope="col" class="num">Month</th></tr></thead>
      <tbody>${models.map((m) => `<tr><th scope="row">${esc(m.model)}${capped(m) ? `<small>${share(m.share)} weekly cap</small>` : ""}</th>
        ${cols.map((k) => cell(label(k), usable(m, k), rough(t, k, m), num(m.windows[k]?.[state.unit]))).join("")}${cell("Month", modelMonth(m), rough(t, "month", m))}</tr>`).join("")}</tbody>
    </table></div>${models.some(capped) ? '<p class="pl-note">100% extrapolates the rate before caps. Only the usable estimate accounts for the model limit.</p>' : ""}`;
  }

  function workload(w) {
    const total = tokenTotal(w.tokens);
    const bits = [w.label];
    if (total && w.tokens.cache_read != null) bits.push(`${share(w.tokens.cache_read / total)} of tokens read from cache`);
    if (w.long_share != null) bits.push(`${share(w.long_share)} of API value from prompts ≥272k`);
    if (admin && w.pct_measured != null) bits.push(`${w.pct_measured}% quota sampled`);
    if (w.confidence === "low") bits.push("low confidence");
    return bits.length > 1 ? `<span>${esc(bits.join(" · "))}</span>` : "";
  }

  function rowDrawer(t, base, open) {
    const keys = Object.keys(t.by_window || {});
    const wins = Object.entries(t.windows || {});
    const winItems = keys.map((k) => {
      const w = t.by_window[k];
      const tok = tokenTotal(w.tokens);
      const isRough = rough(t, k, null);
      return `<div class="pl-exp-item">
        <span class="pl-exp-label">${esc(w.label)}${w.rolling ? " (rolling)" : ""}</span>
        <strong>${isRough ? "≈" : ""}${dollars(w.usd)}${tok ? ` <small>${isRough ? "≈" : ""}${esc(compact(tok))} tokens</small>` : ""}</strong>
      </div>`;
    }).join("");

    const monthTok = tokenBreakdown(t.possible_tokens);
    const extra = wins.map(([, w]) => workload(w)).filter(Boolean);
    if (monthTok) extra.push(`<span>Observed mix · monthly tokens at full use: <b>${esc(monthTok)}</b></span>`);
    if (t.published && base && base.plan_id !== t.plan_id && base.provider === t.provider) {
      const pubBits = Object.keys(t.published)
        .filter((k) => num(t.published[k]) && num(base.published?.[k]))
        .map((k) => `${shortWindowName(k, k)} ${ratioText(t.published[k] / base.published[k])}`);
      if (pubBits.length) extra.push(`<span>${esc(t.provider_label)} published ratio vs ${esc(base.label)}: <b>${esc(pubBits.join(", "))}</b></span>`);
    }
    const lows = wins.filter(([, w]) => w.min_tokens != null).map(([, w]) => `${w.label}: ${compact(w.min_tokens)}`);
    if (lows.length) extra.push(`<span>Lowest estimate per full window: <b>${esc(lows.join(" · "))}</b> (not guaranteed).</span>`);
    if (MIXED_BILLING.includes(t.provider)) extra.push("<span>Paid and included traffic can overlap here. Estimates may include both; change detection is off.</span>");
    if (t.measured_through) extra.push(`<span>Historical estimate through ${esc(trendDate(t.measured_through.slice(0, 10)))}. No current estimate for this selection.</span>`);
    const reasons = ((t.selected || t).reasons || []).filter((code) => code !== "mixed").map((code) => REASONS[code]).filter(Boolean);
    if (reasons.length) extra.push(`<span>Monthly estimate: ${esc(reasons.join("; "))}.</span>`);
    if (t.peak_factor) extra.push(`<span>Off-peak figures. At peak hours the same work uses ${esc(t.peak_factor)}× the quota.</span>`);
    if (!t.confirmed && num(t.monthly_usd) !== null) extra.push("<span>List price not checked by an admin yet.</span>");

    // Admin-only measurement metadata (already gated on the server via _DONOR_FIELDS).
    if (admin && wins.length) {
      const totalCycles = wins.reduce((s, [, w]) => s + (num(w.cycles) || 0), 0);
      const mix = {};
      // Short and model-specific meters can overlap a weekly meter.
      const basis = wins.filter(([k]) => !k.startsWith("m:") && !k.includes("overage"));
      const longest = basis.sort((a, b) => (b[1].span || 0) - (a[1].span || 0))[0];
      basis.filter(([, w]) => w.span === longest?.[1].span).forEach(([, w]) => {
        Object.entries(w.mix || {}).forEach(([m, c]) => { mix[m] = (mix[m] || 0) + (num(c) || 0); });
      });
      const mixTotal = Object.values(mix).reduce((s, v) => s + v, 0);
      const topModels = Object.entries(mix)
        .sort((a, b) => b[1] - a[1])
        .slice(0, 3)
        .map(([m, c]) => `${m} (${share(c / mixTotal)})`)
        .join(", ");
      const spread = longest?.[1]?.spread;
      const adminBits = [
        t.accounts ? plural(t.accounts, "account") : "",
        totalCycles ? plural(totalCycles, "clean cycle") : "",
        spread ? `${longest[1].label} IQR ${dollars(spread[0])}–${dollars(spread[1])}` : "",
        topModels ? `models: ${topModels}` : "",
      ].filter(Boolean);
      if (adminBits.length) extra.push(`<span class="pl-exp-admin">${esc(adminBits.join(" · "))}</span>`);
    }

    return `<div class="pl-exp-wrap" id="pl-exp-${t.plan_id}"${open ? "" : ' aria-hidden="true" inert'}><div class="pl-exp-inner"><div class="pl-exp">
      <div class="pl-exp-wins"><span class="pl-note">Observed mix · full windows</span>${winItems}<button type="button" class="btn sm" data-pl-trend="${t.plan_id}">${t.historical || t.measured_through || t.fallback ? "All history" : "History by model"}</button></div>
      ${modelTable(t)}
      ${extra.length ? `<div class="pl-exp-meta">${extra.join("")}</div>` : ""}
    </div></div></div>`;
  }

  function planRow(t, top, { showProvider, base }) {
    if (t.waiting) {
      return `<li class="pl-item is-waiting">
        <div class="pl-item-main">
          <div class="pl-item-id">
            <span class="pl-item-title"><i class="uz-dot" style="background:${providerColor(t.provider)}"></i><b>${esc(showProvider ? planName(t) : t.label)}</b></span>
            <span class="pl-item-price">${perMonth(t.monthly_usd)}</span>
          </div>
          <p class="pl-item-wait">${t.provider === "mimo" ? "Quota estimates not supported" : t.unset ? "Pick its plan under Accounts to compare it" : "Not enough reliable quota data"}</p>
        </div>
      </li>`;
    }
    const m = measure(t, "month");
    const per1 = measure(t, "per1");
    const isRough = m !== null && rough(t, "month");
    const open = state.expanded.has(t.plan_id);
    const keys = windowKeys(t);
    const winChips = keys
      .map((k) => {
        const v = measure(t, k);
        if (v === null) return "";
        const w = (t.selected?.windows || t.by_window)[k];
        const r = rough(t, k);
        return `<span>${esc(shortWindowName(k, w.label))} <b>${r ? "≈" : ""}${measureText(v, k)}</b></span>`;
      })
      .filter(Boolean);
    const step = !showProvider ? stepUpNote(base, t) : "";
    const range = t.selected || m === null ? "" : modelRange(t);
    const status = m === null ? "No current monthly estimate" : estimateStatus(t);
    const prior = t.fallback;
    const priorModel = prior && t.selected && prior.models?.find((model) => model.model === t.selected.model);
    const previous = !prior?.measured_through || m !== null ? null : t.selected
      ? (priorModel ? modelMonth(priorModel) : null) : measure(prior, "month");
    const caveats = [
      t.historical || t.measured_through ? `Historical${t.measured_through ? " through " + trendDate(t.measured_through.slice(0, 10)) : ""}` : "",
      !t.confirmed && t.monthly_usd != null ? "Unconfirmed price" : "",
      status,
      previous === null ? "" : `Historical ≈${measureText(previous, "month")}/mo through ${trendDate(prior.measured_through.slice(0, 10))}`,
      t.selected && capped(t.selected) ? `${share(t.selected.share)} weekly cap` : "",
    ].filter(Boolean);

    let badge = "";
    if (state.unit === "usd" && per1 !== null) {
      badge = `<span class="pl-mult" title="Estimated API value per $1 of list price">${ratioText(per1)}</span>`;
    } else if (state.unit === "tokens" && per1 !== null) {
      badge = `<span class="pl-mult" title="Estimated tokens per $1 of list price">${compact(per1)}/$</span>`;
    } else {
      badge = `<span class="pl-mult is-none">—</span>`;
    }

    const primaryVal = m === null
      ? `<span class="pl-val-muted">—</span>`
      : `<b class="pl-val-num">${isRough ? "≈" : ""}${measureText(m, "month")}</b><small>/mo</small>`;

    return `<li class="pl-item${isRough ? " is-rough" : ""}${open ? " is-open" : ""}">
      <button type="button" class="pl-item-btn" data-pl-expand="${t.plan_id}" aria-expanded="${open}" aria-controls="pl-exp-${t.plan_id}">
        <div class="pl-item-id">
          <span class="pl-item-title">
            ${showProvider ? `<i class="uz-dot" style="background:${providerColor(t.provider)}"></i>` : ""}
            <b>${esc(showProvider ? planName(t) : t.label)}</b>
            <span class="pl-item-price">${perMonth(t.monthly_usd)}</span>
          </span>
          <span class="pl-item-sub${showProvider ? " has-dot" : ""}">
            ${winChips.join("")}
            ${range ? `<span title="The same quota buys more of some models than of others">${esc(range)}</span>` : ""}
            ${step ? `<span class="pl-step-up">${esc(step)}</span>` : ""}
            <span class="${isRough || !t.confirmed || m === null ? "pl-dated" : ""}">${esc(caveats.join(" · "))}</span>
          </span>
        </div>
        <div class="pl-item-bar">${barHtml(t, m, top)}</div>
        <div class="pl-item-val" title="${esc(status)}">${primaryVal}</div>
        <div class="pl-item-mult">${badge}</div>
        <svg class="pl-chev" viewBox="0 0 12 12" aria-hidden="true"><path d="M4.5 2.5 8 6l-3.5 3.5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>
      </button>
      ${rowDrawer(t, base, open)}
    </li>`;
  }

  function planGroups(rows) {
    if (state.group === "price") {
      const points = [...new Set(rows.map((t) => pricePoint(t.monthly_usd)))].sort((a, b) => (a ?? Infinity) - (b ?? Infinity));
      return points.map((point) => {
        const items = rows
          .filter((t) => pricePoint(t.monthly_usd) === point)
          .sort(byPrice);
        return {
          title: point === null ? "Unpriced" : `Around $${point}/mo`,
          sub: items.length > 1 ? `${items.length} plans · by list price` : "",
          provider: null,
          rows: items,
        };
      });
    }
    return [...new Set(rows.map((t) => t.provider))]
      .map((p) => {
        const items = rows.filter((t) => t.provider === p).sort(byPrice);
        return {
          title: items[0].provider_label,
          sub: items.length > 1 ? `${items.length} tiers · cheapest first` : "",
          provider: p,
          rows: items,
        };
      })
      .sort((a, b) => b.rows.length - a.rows.length || a.title.localeCompare(b.title));
  }

  function renderCompare() {
    syncPressed("[data-pl-groups]", "data-pl-group", state.group);
    syncPressed("[data-pl-units]", "data-pl-unit", state.unit);
    const el = $('[data-pl-view="compare"]');
    const tiers = measuredTiers();
    const picker = $("[data-pl-model]");
    const names = [...new Set(tiers.flatMap((t) => (t.models || []).map((m) => m.model)))].sort();
    if (state.model && !names.includes(state.model)) names.push(state.model);
    picker.innerHTML = names.length ? `<option value="">Observed mix</option>${names.map((name) => `<option value="${esc(name)}">${esc(name)}</option>`).join("")}` : "";
    picker.value = state.model;
    picker.hidden = !names.length || state.tab !== "compare";
    const rows = state.model ? tiers.map((t) => ({ ...t, selected: t.models?.find((m) => m.model === state.model) })).filter((t) => t.selected) : [...tiers, ...waitingPlans()];
    if (!rows.length && state.model) {
      el.innerHTML = `<p class="uz-panel uz-empty">No visible estimate for ${esc(state.model)}. Try another range or Observed mix.</p>`;
      return;
    }
    if (!rows.length) {
      el.innerHTML = `<section class="uz-panel"><p class="uz-empty">No plans measured yet. Plans appear once Fuse reads a subscription account's quota and sees traffic; a monthly figure needs a weekly or monthly window.</p></section>`;
      return;
    }

    const byPriceMode = state.group === "price";
    const groups = planGroups(rows);
    const colVal = state.unit === "tokens" ? "Tokens / mo" : "API value / mo";
    const colMult = "Per $1";
    const scale = state.model ? groupScaleTop(rows) : null;

    const sections = groups.map((g, idx) => {
      const measuredInGroup = g.rows.filter((t) => !t.waiting && measure(t, "month") !== null);
      const top = scale ?? groupScaleTop(measuredInGroup);
      const base = !byPriceMode ? measuredInGroup[0] || null : null;
      const head = idx === 0
        ? `<div class="pl-col-labels" aria-hidden="true"><span></span><span>${esc(colVal)}</span><span>${esc(colMult)}</span><span></span></div>`
        : "";
      return `<section class="uz-panel pl-group-card">
        <header class="pl-group-head">
          <div class="pl-group-title">
            ${g.provider ? `<i class="uz-dot" style="background:${providerColor(g.provider)}"></i>` : ""}
            <h2>${esc(g.title)}</h2>
            ${g.sub ? `<span class="pl-group-sub">${esc(g.sub)}</span>` : ""}
          </div>
          ${head}
        </header>
        <ul class="pl-list">
          ${g.rows.map((t) => planRow(t, top, {
            showProvider: byPriceMode,
            base,
          })).join("")}
        </ul>
      </section>`;
    }).join("");

    const notes = [];
    if (state.unit === "usd") notes.push('<span class="pl-key"><i class="pl-key-tick"></i>Monthly list price</span>');
    if (tiers.some((t) => rough(t, "month"))) notes.push('<span class="pl-key"><i class="pl-key-rough"></i>≈ Limited or variable data</span>');
    notes.push("<span>Tokens include cache reads and writes. Estimates exclude bonus resets and offer boosts. Open a plan for workload and coverage.</span>");
    notes.push("<span>Confidence refers to estimated usage, not the subscription price.</span>");
    if (tiers.some((t) => t.historical || t.measured_through || t.fallback)) notes.push("<span>Historical figures use earlier measurements, not current evidence.</span>");
    if (rows.some((t) => !t.confirmed)) notes.push("<span>Some list prices are unconfirmed (editable in Admin › Pricing).</span>");

    const context = state.model ? `Only visible ${esc(state.model)} estimates · one scale across plans.` : "Each plan’s observed workload · bars scale within each group.";
    el.innerHTML = `<p class="pl-note">${context} Full-use estimates per list dollar aren’t savings. Models, prompt lengths and caching differ; see Accounts for included use.</p>${sections}<footer class="pl-footer-notes">${notes.join("")}</footer>`;
  }

  /* —— Value history —— */
  const historyView = $('[data-pl-view="history"]');
  const trendValue = (v) => state.unit === "usd" ? dollars(v) : compact(v);
  const trendDate = (day) => when(day + "T00:00:00Z", { ...DATE, timeZone: "UTC" });

  function priceFields(price, months) {
    return `<div class="pl-edit-row">
      <label>Price paid (USD)<input type="number" name="price_usd" min="0" step="0.01" inputmode="decimal" placeholder="Unknown" value="${esc(price ?? "")}"></label>
      <label>Billed<select name="period_months">${PERIODS.map(([n, l]) => `<option value="${n}"${n === months ? " selected" : ""}>${l}</option>`).join("")}</select></label>
    </div>
    <p class="pl-hint">Enter 0 for complimentary access or the amount paid per billing period. Blank means unknown; cost totals use list price.</p>`;
  }

  function historyPeriod(p, model, index) {
    const account = accountById(p.account_id);
    const series = p.series.find((s) => s.model === model);
    const status = p.price_usd === null ? "Price unknown" : p.price_usd === 0 ? "Complimentary" : `Paid · ${perMonth(p.monthly_usd)}`;
    const dates = p.start ? `${trendDate(p.start.slice(0, 10))} – ${p.end ? trendDate(p.end.slice(0, 10)) : "present"}` : "";
    const period = p.end && p.start?.slice(0, 10) === p.end.slice(0, 10)
      ? `${trendDate(p.start.slice(0, 10))} · ${p.start.slice(11, 16)}–${p.end.slice(11, 16)} UTC` : dates;
    return `<section class="pl-period">
      <div class="pl-block-head"><strong>${esc(account?.name || `Account ${p.account_id}`)}</strong>
        <span class="pl-period-price">${esc(status)}</span></div>
      <div class="pl-block-head"><small>${esc(period)}</small>
        ${series ? `<span>${plural(series.cycles || p.cycles, "cycle")} · avg <b>${series.confidence === "high" ? "" : "≈"}${esc(trendValue(series[state.unit]))}</b></span>` : ""}</div>
      ${p.period_id && editable(account) ? `<details class="pl-fold"><summary>${p.price_usd === null ? "Set" : "Edit"} price paid</summary>
        <form class="pl-edit" data-pl-period="${p.period_id}" data-id="${p.account_id}">
          ${priceFields(p.price_usd, p.period_months)}
          <p class="pl-hint">Applies to this whole period. For a price change mid-plan, use Accounts › Edit plan and set the change date.</p>
          <p class="pl-msg" role="alert" data-pl-msg></p>
          <div><button class="btn sm" type="submit">Save price</button></div>
        </form></details>` : ""}
      ${series ? `<div data-pl-period-plot="${index}"></div>` : `<p class="uz-sub">No estimate for ${esc(model)} in this period.</p>`}
    </section>`;
  }

  function historyTier(id) {
    const current = data.tiers.find((t) => t.plan_id === id);
    if (current) return current;
    const plan = data.catalog.find((c) => c.id === id);
    if (!plan) return null;
    const provider = [...data.tiers, ...data.accounts].find((t) => t.provider === plan.provider);
    return { ...plan, plan_id: id, provider_label: plan.provider_label || provider?.provider_label || capitalize(plan.provider.replaceAll("_", " ")) };
  }

  function historySelection(id) {
    const meters = historyData.tiers[id];
    const preferred = ["7d", "30d", "plan", "1d", "5h"];
    const rank = (m) => {
      const index = preferred.indexOf(m.k.split(":").at(-1));
      return index < 0 ? preferred.length : index;
    };
    meters.sort((a, b) => rank(a) - rank(b) || b.series.length - a.series.length || a.k.localeCompare(b.k));
    const model = state.models.has(id) ? state.models.get(id) : state.model || null;
    const meter = meters.find((m) => m.k === state.meters.get(id))
      || meters.find((m) => m.series.some((s) => s.model === model && s.trend?.[state.unit]?.percent != null))
      || meters.find((m) => m.series.some((s) => s.model === model)) || meters[0];
    const selected = meter.series.find((s) => s.model === model) || meter.series[0];
    return { meters, meter, selected };
  }

  function historyShortcut(t) {
    const { meter, selected } = historySelection(t.plan_id);
    const { signal, caution } = trendSignal(selected);
    const context = [shortWindowName(meter.k, meter.label), selected.model || "All models", caution].filter(Boolean);
    return `<button type="button" data-pl-jump="${t.plan_id}"><span>${esc(planName(t))}</span>${signal}<small>${esc(context.join(" · "))}</small></button>`;
  }

  function historyRow(t) {
    const id = t.plan_id;
    const { meters, meter, selected } = historySelection(id);
    const series = meter.series;
    const accounts = meter.accounts || [];
    const split = accounts.length > 0 && state.byAccount.has(id);
    const count = new Set(accounts.map((p) => p.account_id)).size;
    const splitLabel = count > 1 ? `By account (${count})` : accounts.length > 1 ? `By period (${accounts.length})` : "Account details";
    const windows = meters.map((m, i) => `<button type="button" data-pl-window="${i}" aria-pressed="${m === meter}" class="${m === meter ? "on" : ""}">${esc(shortWindowName(m.k, m.label))}</button>`);
    const alternative = meters.find((m) => m.series.length > 1);
    const hint = alternative ? `Select ${shortWindowName(alternative.k, alternative.label)} for individual models.` : "No single-model estimate available.";
    const options = series.map((s, i) => {
      const v = s[state.unit];
      return `<button type="button" class="pl-series" data-pl-series="${i}" aria-pressed="${s === selected}">
        <span>${esc(s.model || "All models")}${s.model ? `<small>${plural(s.cycles, "cycle")}${capped(s) ? ` · ${share(s.share)} cap` : ""}</small>` : ""}</span>
        <strong>${s.confidence === "high" ? "" : "≈"}${esc(trendValue(v))}</strong>
      </button>`;
    });
    return `<article class="pl-trend" data-pl-history="${id}" style="--series:${providerColor(t.provider)}" tabindex="-1">
      <header class="pl-block-head"><h3><i class="uz-dot"></i>${esc(planName(t))} <small>${perMonth(t.monthly_usd)} list</small></h3>
        <div class="pl-actions">
          ${accounts.length ? `<button type="button" class="btn sm ghost pl-split" data-pl-split aria-pressed="${split}">${split ? "Combined view" : splitLabel}</button>` : ""}
          <div class="uz-seg uz-seg-sm" role="group" aria-label="Quota window">${windows.join("")}</div>
        </div></header>
      <div class="pl-trend-body">
        <div class="pl-series-list" role="group" aria-label="Show history by model">
          <p>${esc(meter.label)} average</p>${options.join("")}
          ${series.length === 1 ? `<small>${esc(hint)}</small>` : ""}
        </div>
        <div class="pl-trend-chart" data-pl-chart="${meters.indexOf(meter)}" data-series="${series.indexOf(selected)}">
          ${split ? accounts.map((p, i) => historyPeriod(p, selected.model, i)).join("") : ""}
        </div>
      </div>
    </article>`;
  }

  function mixedModels(p) {
    return p.series.length !== 2 || p.series[1].cycles !== p.cycles;
  }

  function drawTrends(rows = historyView.querySelectorAll("[data-pl-history]")) {
    if (!historyData || state.tab !== "history") return;
    rows.forEach((row) => {
      const el = row.querySelector("[data-pl-chart]");
      const meter = historyData.tiers[row.dataset.plHistory][el.dataset.plChart];
      const selected = meter.series[el.dataset.series];
      const accounts = meter.accounts || [];
      // Fixed ranges include days without measurements, even before the first point.
      const start = state.allHistory ? historyData.tiers[row.dataset.plHistory].map((m) => m.series[0].points[0]?.day).sort()[0]
        : new Date(Date.parse(historyData.today) - (state.days - 1) * DAY * 1000).toISOString().slice(0, 10);
      if (!accounts.length || !state.byAccount.has(Number(row.dataset.plHistory))) {
        const relevant = accounts.filter((p) => p.series.some((s) => s.model === selected.model));
        let note = "";
        if (!selected.model && !admin) note = "Plan-wide estimate";
        else if (relevant.length > 1) note = new Set(relevant.map((p) => p.account_id)).size > 1 ? "Combined accounts" : "Combined periods";
        else if (!selected.model && relevant.some(mixedModels)) note = "Mixed models";
        drawTrend(el, selected, meter.label, note, start, trendTop(selected));
        return;
      }
      const samples = accounts.map((p) => p.series.find((s) => s.model === selected.model));
      const max = Math.max(...samples.filter(Boolean).map(trendTop));
      el.querySelectorAll("[data-pl-period-plot]").forEach((plot) => {
        const i = plot.dataset.plPeriodPlot;
        const p = accounts[i];
        const mixed = !selected.model && mixedModels(p);
        drawTrend(plot, samples[i], meter.label, mixed ? "Mixed or unknown models" : "", start, max);
      });
    });
  }

  function trendTop(series) {
    const top = series[state.unit] * (1 + historyData.threshold);
    return niceMax(Math.max(top, ...series.points.map((p) => p[state.unit])) * 1.06);
  }

  function trendSignal(series) {
    const t = series.trend?.[state.unit];
    const notes = t?.caution ? t.caution.split("; ") : [];
    if (notes.includes("No shared plan period")) return { signal: '<b class="pl-insufficient">Not comparable</b>', caution: notes.join(" · ") };
    const p = num(t?.percent);
    if (p === null || num(t.before) === null || num(t.after) === null) return { signal: '<b class="pl-insufficient">Not enough data</b>', caution: notes.join(" · ") };
    if (series.confidence === "low" && !notes.includes("Limited evidence")) notes.push("Limited evidence");
    const caution = notes.join(" · ");
    if (p === 0) return { signal: "<b>Stable · 0%</b>", caution };
    const change = `${p > 0 ? "↑" : "↓"} ${Math.abs(p)}% ${p > 0 ? "more" : "less"}`;
    if (Math.abs(p) < historyData.threshold * 100) return { signal: `<b>${change}</b>`, caution };
    return { signal: `<b class="pl-shift ${p > 0 ? "pl-done" : "pl-flag"}">${change}</b>`, caution };
  }

  function trendSummary(series, label, mixed) {
    const t = series.trend?.[state.unit];
    const heading = `<div class="pl-trend-summary"><strong>${esc(series.model || "All models")}</strong><span>${esc([plural(series.points.length, "observation"), mixed].filter(Boolean).join(" · "))}</span></div>`;
    const cap = capped(series) ? `<p class="pl-note warn">100% extrapolation only · usable share capped at ${share(series.share)}.</p>` : "";
    const { signal, caution } = trendSignal(series);
    if (!t || num(t.before) === null || num(t.after) === null) {
      return `${heading}${cap}<p class="pl-note">${signal}${caution ? ` · ${esc(caution)}` : ""}</p>`;
    }
    const unit = state.unit === "usd" ? "API value" : "tokens";
    const other = num(series.trend[state.unit === "usd" ? "tokens" : "usd"]?.percent);
    const context = other === null || caution.includes("No shared plan period") ? "" : ` · ${state.unit === "usd" ? "Tokens" : "API value"} ${other > 0 ? "+" : ""}${other}%`;
    const dates = (a, b) => a === b ? trendDate(a) : `${a.slice(0, 4) === b.slice(0, 4) ? dayLabel(a) : trendDate(a)} – ${trendDate(b)}`;
    const value = state.unit === "usd" ? money : (v) => intFmt.format(Math.round(v));
    const period = (name, v, a, b) => `<div>${name} <b>${esc(value(v))}</b><small>${esc(dates(a, b))}</small></div>`;
    return `${heading}${cap}<div class="pl-trend-change">
      <div>${signal}<small>${unit} · ${esc(label + context)}</small></div>
      ${period("Earlier", t.before, t.from, lastDay(t.split))}${period("Recent", t.after, t.split, t.through)}
      ${caution ? `<p class="pl-note warn">${esc(caution)}</p>` : ""}
    </div>`;
  }

  function drawTrend(el, series, label, mixed, startDay, max) {
    const width = Math.floor(el.clientWidth);
    if (width < 120) return;
    const { points } = series;
    const summary = trendSummary(series, label, mixed);
    if (!points.length) {
      el.innerHTML = `${summary}<p class="uz-sub">${series.model ? "Mixed usage can inform an estimate without enough single-model evidence to plot." : "Too little quota use to plot."}</p>`;
      return;
    }
    const unit = state.unit;
    const ref = series[unit], margin = ref * historyData.threshold;
    const ticks = [0, max / 2, max];
    const left = Math.max(...ticks.map((v) => trendValue(v).length)) * 7.5 + 12;
    const right = width - 7;
    const day = (d) => Date.parse(d) / (DAY * 1000);
    const start = day(startDay), end = day(historyData.today);
    const x = (d) => start === end ? (left + right) / 2 : left + (d - start) * (right - left) / (end - start);
    const y = (v) => 119 - 110 * v / max;
    const dates = new Map(points.map((p) => [day(p.day), p]));
    const axis = ticks.map((v) => `<line class="grid" x1="${left}" x2="${right}" y1="${y(v)}" y2="${y(v)}"/><text class="axis" text-anchor="end" x="${left - 7}" y="${y(v) + 4}">${esc(trendValue(v))}</text>`);
    // Whole-day steps back from today, so labels are evenly spaced.
    const labels = Math.max(1, Math.floor((right - left) / (end - start > 330 ? 110 : 72)));
    const step = Math.max(1, Math.ceil((end - start) / labels));
    for (let d = end; d >= start; d -= step) {
      const date = new Date(d * DAY * 1000).toISOString().slice(0, 10);
      const anchor = start === end ? "middle" : d === end ? "end" : x(d) - left < 24 ? "start" : "middle";
      axis.push(`<text class="axis" x="${x(d)}" y="139" text-anchor="${anchor}">${esc(end - start > 330 ? date : dayLabel(date))}</text>`);
    }
    // Faint across days without a measurement: they are neither zero nor a repeat of the last value.
    const at = (p) => `${x(day(p.day))},${y(p[unit])}`;
    const path = points.map((p) => `${dates.has(day(p.day) - 1) ? "L" : "M"}${at(p)}`).join("");
    const gaps = points.slice(1).map((p, i) => (dates.has(day(p.day) - 1) ? "" : `M${at(points[i])}L${at(p)}`)).join("");
    const dots = points.map((p) => `<circle cx="${x(day(p.day))}" cy="${y(p[unit])}" r="${points.length > 90 ? 2 : 3.5}" fill="${p.open ? "var(--panel)" : "var(--series)"}" stroke="var(--series)" stroke-width="1.5"/>`);
    const band = points.length < 2 ? "" : `<rect x="${left}" width="${right - left}" y="${y(ref + margin)}" height="${y(ref - margin) - y(ref + margin)}" fill="var(--series)" opacity=".11"/>
      <line x1="${left}" x2="${right}" y1="${y(ref)}" y2="${y(ref)}" stroke="var(--series)" stroke-dasharray="4 4"/>`;
    el.innerHTML = `${summary}
      <div class="pl-plot"><svg width="${width}" height="148" viewBox="0 0 ${width} 148" tabindex="0" role="slider" aria-label="${esc(label)} capacity, ${esc(series.model || "all models")}, UTC" aria-valuemin="0" aria-valuemax="${points.length - 1}">
        ${axis.join("")}${band}<path class="line gap" stroke="var(--series)" d="${gaps}"/><path class="line" stroke="var(--series)" d="${path}"/>${dots.join("")}
        <line class="cursor" y1="8" y2="119"/><circle class="pl-marker" r="6" fill="none" stroke="var(--series)"/></svg></div>
      <div class="pl-readout"></div>`;
    const plot = el.querySelector("svg"), cursor = plot.querySelector(".cursor"), out = el.querySelector(".pl-readout");
    const marker = plot.querySelector(".pl-marker");
    const days = points.map((p) => day(p.day));
    let current;
    function inspect(index) {
      const next = Math.max(0, Math.min(points.length - 1, index));
      if (current === next) return;
      current = next;
      const p = points[current], d = days[current];
      const factor = admin || el.hasAttribute("data-pl-period-plot") ? num(p.factor) : null;
      const adjustment = factor === 0 ? "Mixed offer rates · normalized" : factor > 1 ? `${factor}× offer · normalized` : "";
      const value = money(p.usd), tokens = `${compact(p.tokens)} tokens`;
      const sample = p.measured_pct != null ? `${p.measured_pct}% quota sampled` : "";
      const notes = [sample, p.cache_share != null ? `${share(p.cache_share)} cache reads` : "", adjustment].filter(Boolean).join(" · ");
      out.innerHTML = `<span>Through ${esc(trendDate(p.day))}${p.open ? " · provisional" : ""}</span>
        <strong>${esc(unit === "usd" ? value : tokens)}</strong> <span>${esc(unit === "usd" ? tokens : value)}</span>
        ${notes ? `<small>${esc(notes)}</small>` : ""}`;
      plot.setAttribute("aria-valuenow", current);
      plot.setAttribute("aria-valuetext", out.textContent.trim());
      cursor.setAttribute("x1", x(d));
      cursor.setAttribute("x2", x(d));
      marker.setAttribute("cx", x(d));
      marker.setAttribute("cy", y(p[unit]));
    }
    function point(e) {
      const pos = e.clientX - plot.getBoundingClientRect().left;
      let lo = 0, hi = days.length - 1;
      while (lo < hi) {
        const mid = (lo + hi) >> 1;
        if (pos > (x(days[mid]) + x(days[mid + 1])) / 2) lo = mid + 1;
        else hi = mid;
      }
      inspect(lo);
    }
    plot.addEventListener("pointermove", point);
    plot.addEventListener("pointerdown", point);
    plot.addEventListener("pointerleave", (e) => { if (e.pointerType === "mouse" && !plot.matches(":focus-visible")) inspect(points.length - 1); });
    plot.addEventListener("keydown", (e) => {
      const next = { ArrowLeft: current - 1, ArrowRight: current + 1, Home: 0, End: points.length - 1 }[e.key];
      if (next == null) return;
      e.preventDefault();
      inspect(next);
    });
    inspect(points.length - 1);
  }

  function renderHistory() {
    if (!historyData || state.tab !== "history") return;
    const rows = Object.keys(historyData.tiers).map((id) => historyTier(Number(id))).filter(Boolean);
    if (!rows.length) {
      historyView.innerHTML = `<p class="uz-panel uz-empty">No qualifying quota measurements${!state.allHistory ? " in this range. Try All." : " yet. A window needs at least 5% of clean quota use."}</p>`;
      return;
    }
    const groups = planGroups(rows);
    historyView.innerHTML = `<p class="pl-note">Recent vs earlier · ${state.unit === "usd" ? "API value" : "tokens"} per full window. Arrows show observed changes, not confirmed plan changes. Color highlights shifts of at least ${pct(historyData.threshold * 100)}.</p>
      <nav class="pl-overview" aria-label="Plan trends across accounts">${groups.flatMap((g) => g.rows.map(historyShortcut)).join("")}</nav>
      <div class="pl-how"><p><i></i>Estimate <i class="open"></i>Provisional <i class="avg"></i>Average</p>
      <details><summary>Reading the chart</summary>
        ${data.accounts.length ? "<p>By account shows each plan period on the same dates and scale. Set the price paid to distinguish complimentary and paid access. List price alone never marks an account as paid.</p>" : ""}
        <p>The overview combines accounts for the selected model and window. We compare quota-weighted rates in two calendar halves, with at least two qualifying days in each. Neutral arrows show smaller changes. Stable means 0% measured change, not proof of unchanged limits. Without a shared plan period, the halves aren’t comparable.</p>
        <p>Each dot estimates a full window through that UTC date. Small samples can span days. Open circles can change. A faint line crosses dates without an estimate, not zero usage.</p>
        <p>Early resets aren’t extra plan value. An offer rate on a point marks actual adjustments to standard rates, not eligibility for the whole day.</p>
        <p>Shading marks ±${pct(historyData.threshold * 100)} around the average, not a confidence interval or a confirmed change. API prices, model mix, cache use and traffic outside Fuse can affect estimates.</p>
        <p>“All models” includes mixed usage across the plan. Model rows say what a full window buys on that model alone, ${admin ? "across accounts" : "on accounts you own"}; mixed usage can inform estimates. Model dots need sufficiently isolated usage. Tokens include cache reads and writes. Separate quota limits are shown independently.</p>
        <p>≈ means limited or variable data. Each cycle needs at least 5 percentage points of clean use. Repricing can change past estimates. For mixed billing, some paid traffic may be included.</p>
      </details></div>` + groups.map((g) => `<section class="uz-panel pl-group-card"><header class="pl-group-head"><div class="pl-group-title"><h2>${esc(g.title)}</h2></div></header>${g.rows.map(historyRow).join("")}</section>`).join("");
    drawTrends();
  }

  async function showHistory(id) {
    if (state.tab !== "history" || !data) return;
    if (!historyData) {
      historyController?.abort();
      const own = (historyController = new AbortController());
      historyView.innerHTML = '<p class="uz-caption">Loading history…</p>';
      try {
        const r = await fetch(`/plans/history.json?days=${state.allHistory ? 0 : state.days}`, { signal: own.signal });
        if (r.status === 401) return location.assign("/login");
        if (!r.ok) throw new Error("history");
        const fresh = await r.json();
        if (historyController !== own) return;
        historyData = fresh;
      } catch (err) {
        if (err.name !== "AbortError") historyView.innerHTML = '<p class="uz-panel uz-empty">Could not load history. <button type="button" class="btn sm" data-pl-retry>Try again</button></p>';
        return;
      }
    }
    renderHistory();
    if (id && state.tab === "history") {
      const row = historyView.querySelector(`[data-pl-history="${id}"]`);
      row?.focus({ preventScroll: true });
      row?.scrollIntoView({ block: "center" });
    }
  }

  /* —— Your accounts —— */
  function renderSummary() {
    const el = $("[data-pl-sum]");
    const t = data.totals || {};
    const accounts = data.accounts;
    el.closest(".pl-accounts").hidden = !accounts.length;
    if (!accounts.length) {
      el.hidden = true;
      return;
    }
    el.hidden = false;
    // Totals leave disabled accounts out; the value used still counts them.
    const active = accounts.filter((a) => !a.disabled);
    const priced = active.filter((a) => num(a.month.cost_usd) !== null).length;
    const listPrices = active.filter((a) => a.plan.price_source === "list").length;
    const measured = active.filter((a) => num(a.month.possible_usd) !== null);
    const possible = num(t.possible_usd);
    const util = num(t.utilization);
    const off = accounts.length - active.length;
    const cost = priced ? money(t.cost_usd) : active.length ? "No prices yet" : "No active plans";
    const coverage = [priced === active.length ? plural(priced, "account") : `${priced} of ${plural(active.length, "account")} priced`,
      listPrices ? `${listPrices} at list price` : ""].filter(Boolean).join(" · ");
    const capacity = [`${measured.length} of ${active.length} measured`, util === null ? "" : `${share(util)} est. utilization`];
    const included = accounts.filter((a) => a.month.realized_usd != null);
    const partial = accounts.some((a) => a.month.unpriced || a.unmetered_share || MIXED_BILLING.includes(a.provider));
    const scope = included.length < accounts.length ? `${included.length} of ${plural(accounts.length, "account")} measured`
      : off ? `Includes ${plural(off, "disabled account")}` : "All accounts";
    el.innerHTML = `
      <div><dt>Monthly cost</dt><dd>${cost}<small>${active.length ? coverage : "Disabled plans excluded"}</small></dd></div>
      ${measured.length ? `<div><dt>Est. API capacity / mo</dt><dd>${money(possible)}<small>${capacity.filter(Boolean).join(" · ")}</small></dd></div>` : ""}
      <div><dt>Included API value · ${data.days}d</dt><dd>${included.length ? money(t.realized_usd) : "Unknown"}<small>${scope}${partial ? " · partial or uncertain" : ""}</small></dd></div>`;
  }
  // "Claude Gpt · Weekly" -> "Claude Gpt": one row per metered group, shortest window first.
  function quotaGroup(w) {
    const label = String(w.label || "");
    const cut = label.lastIndexOf(" · ");
    return cut < 0 ? "" : label.slice(0, cut);
  }
  function quotaLine(w) {
    const stale = w.stale || (w.reset_at && w.reset_at * 1000 <= Date.now());
    const p = stale ? null : num(w.pct);
    const fill = Math.max(0, Math.min(100, p || 0));
    const bits = [stale ? "Awaiting fresh reading" : resetText(w.reset_at), w.rolling ? "rolling" : "", w.capacity ? `Est. ${dollars(w.capacity.usd)} at 100%${w.capacity.limited ? " · limited" : ""}` : ""].filter(Boolean);
    return `<div class="pl-q">
      <span class="pl-q-name">${esc(w.label)}</span>
      ${p === null ? "" : `<span class="pl-meter${p >= 90 ? " is-high" : ""}" role="meter" aria-label="${esc(w.label)} quota used" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${fill}"><span style="width:${fill}%"></span></span>`}
      <b>${stale ? "Stale" : p === null ? "No reading" : pct(p) + " used"}</b>
      ${bits.length ? `<small>${bits.map((b) => `<span>${esc(b)}</span>`).join("")}</small>` : ""}
    </div>`;
  }
  function planCell(a) {
    const p = a.plan;
    const name = p.label || (p.detected ? capitalize(p.detected) : "");
    let source = "no price";
    if (!p.label && p.detected) source = "detected, not in catalog";
    else if (p.price_source === "own") source = p.price_usd === 0 ? "complimentary" : p.period_months > 1 ? `paid every ${p.period_months} mo` : "paid monthly";
    else if (p.price_source === "list") source = p.list_confirmed ? "list price" : "list price (unconfirmed)";
    const price = num(p.monthly_usd) !== null ? ` ${perMonth(p.monthly_usd)}` : "";
    return `<span><b>${esc(name || "No plan")}</b>${price}</span><span>${esc(source)}</span>`;
  }
  function editForm(a) {
    const p = a.plan;
    const plans = (data.catalog || []).filter((c) => c.provider === a.provider);
    const picked = p.confirmed ? p.plan_id : null;
    const auto = p.detected ? `Auto: ${p.detected}` : "Automatic";
    const price = p.price_source === "own" && num(p.price_usd) !== null ? String(p.price_usd) : "";
    return `<div class="pl-edit-wrap${state.editing === a.id ? " is-open" : ""}" id="pl-edit-${a.id}"${state.editing === a.id ? "" : ' aria-hidden="true" inert'}><div class="pl-edit-inner"><form class="pl-edit" data-pl-form="${a.id}">
      <label>Plan<select name="plan_id"><option value="">${esc(auto)}</option>${plans
        .map((c) => `<option value="${c.id}"${c.id === picked ? " selected" : ""}>${esc(c.label)} · ${perMonth(c.monthly_usd)}</option>`)
        .join("")}</select></label>
      ${priceFields(price, p.period_months || 1)}
      <label>Plan changed on<input type="date" name="changed_on" max="${new Date().toISOString().slice(0, 10)}"></label>
      <p class="pl-hint">Pick a plan and date to start a new period, even on the same tier when a promotion ends. Leave the date blank to correct the current period.</p>
      <label class="check"><input type="checkbox" name="fuse_only"${a.fuse_only ? " checked" : ""}>Used only through Fuse</label>
      <p class="pl-msg" role="alert" data-pl-msg></p>
      <div class="pl-actions"><button type="submit" class="btn sm">Save</button><button type="button" class="btn ghost sm" data-pl-cancel="${a.id}">Cancel</button></div>
    </form></div></div>`;
  }
  function accountRow(a) {
    const m = a.month;
    const open = state.account === a.id;
    const util = num(m.utilization);
    const owner = admin && !a.own && a.owner && a.owner !== a.name ? `<span>Owner: ${esc(a.owner)}</span>` : "";
    const meta = a.read_at ? "Updated " + ago(a.read_at) : "No readings yet";
    const notes = [];
    if (num(a.offsite_share) > 0) notes.push(`<p class="pl-note warn">${share(a.offsite_share)} of measured quota movement was unexplained. Usage outside Fuse can distort estimates.</p>`);
    if (MIXED_BILLING.includes(a.provider)) notes.push('<p class="pl-note warn">Paid and included traffic may overlap. Value and utilization are uncertain.</p>');
    if (m.possible_usd != null && (m.limited || m.confidence === "low") && !MIXED_BILLING.includes(a.provider)) {
      notes.push(`<p class="pl-note warn">Monthly usage estimate: ${esc(estimateStatus(m))}.</p>`);
    }
    if (m.unpriced) notes.push(`<p class="pl-note warn">Partial API value: ${plural(m.unpriced, "usage record")} without a price.</p>`);
    if (num(a.unmetered_share) > 0) notes.push(`<p class="pl-note">${share(a.unmetered_share)} of requests lacked token counts.</p>`);
    if (m.bonus_resets && m.bonus_usd > 0) notes.push(`<p class="pl-note">${plural(m.bonus_resets, "early reset")} gave back about ${money(m.bonus_usd)} of quota in ${data.days}d. It counts as bonus use, not plan value.</p>`);
    if (num(m.offer_usd) >= 0.01) notes.push(`<p class="pl-note">Limited-time offers covered about ${money(m.offer_usd)} of use in ${data.days}d. It counts as bonus use, not plan value.</p>`);
    const period = [];
    if (m.current_usd != null) period.push(`Current period in range: ${money(m.current_usd)} included`);
    if (m.available_usd != null) period.push(`est. ${perMonth(m.available_usd)} available${m.bonus_usd > 0 || m.offer_usd > 0 ? " with bonuses" : ""}`);
    if (m.current_usd != null && m.realized_per_dollar != null && !a.disabled) {
      period.push(`${ratioText(m.realized_per_dollar)} effective API value per ${a.plan.price_source === "own" ? "paid" : "list"} dollar at this monthly pace`);
    }
    if (period.length) notes.unshift(`<p class="pl-note">${esc(period.join(" · "))}</p>`);
    const badge = `<span class="pl-mult">${util === null ? "—" : share(util)}</span>`;
    const actions = editable(a) ? `<div class="pl-acct-actions">
        <button type="button" class="btn ghost sm" data-pl-open="${a.id}" aria-expanded="${open}" aria-controls="pl-detail">${open ? "Hide details" : "Details"}</button>
        <button type="button" class="btn ghost sm" data-pl-edit="${a.id}" aria-expanded="${state.editing === a.id}" aria-controls="pl-edit-${a.id}">${a.plan.label || a.plan.detected ? "Edit plan" : "Pick a plan"}</button>
      </div>` : "";
    return `<li class="pl-acct${open ? " is-open" : ""}">
      <div class="pl-acct-top">
        <div class="pl-acct-id">
          <div class="pl-acct-name"><h3 id="pl-acct-${a.id}">${esc(a.name)}</h3>${a.disabled ? '<span class="pl-disabled">Disabled</span>' : ""}</div>
          <p class="pl-acct-meta">${planCell(a)}${owner}<span>${esc(meta)}</span></p>
        </div>
        <div class="pl-acct-stat"><span>Included · ${data.days}d</span><b class="pl-val-num">${m.realized_usd == null ? "Unknown" : money(m.realized_usd)}</b></div>
        <div class="pl-acct-stat"><span>Est. utilization</span>${badge}</div>
      </div>
      <div class="pl-acct-body">
        <div class="pl-acct-quota">${a.windows.length ? [...a.windows].sort((x, y) => quotaGroup(x).localeCompare(quotaGroup(y)) || (num(x.span) || 0) - (num(y.span) || 0)).map(quotaLine).join("") : `<p class="uz-quiet">${a.provider === "mimo" ? "MiMo quota readings are not supported." : "No quota reading yet"}</p>`}</div>
        ${actions}
      </div>
      ${notes.join("")}
      ${editable(a) ? editForm(a) : ""}
    </li>`;
  }
  function renderAccounts() {
    renderSummary();
    const el = $("[data-pl-accounts]");
    const box = $("[data-pl-detail]");
    if (el.contains(box)) el.after(box);
    if (!data.accounts.length) {
      el.innerHTML = '<section class="uz-panel"><p class="uz-empty">Accounts appear here once Fuse reads a subscription account\'s quota.</p></section>';
      return;
    }
    if (state.editing && !accountById(state.editing)) state.editing = 0;
    const providers = [...new Set(data.accounts.map((a) => a.provider))];
    el.innerHTML = providers.map((p) => {
      const rows = data.accounts.filter((a) => a.provider === p);
      const cost = rows.reduce((s, a) => s + (a.disabled ? 0 : num(a.month.cost_usd) || 0), 0);
      const sub = [rows.length > 1 ? plural(rows.length, "account") : "", cost ? perMonth(cost) : ""].filter(Boolean).join(" · ");
      return `<section class="uz-panel pl-group-card" aria-labelledby="pl-prov-${esc(p)}">
        <header class="pl-group-head">
          <div class="pl-group-title">
            <i class="uz-dot" style="background:${providerColor(p)}"></i>
            <h2 id="pl-prov-${esc(p)}">${esc(rows[0].provider_label)}</h2>
            ${sub ? `<span class="pl-group-sub">${esc(sub)}</span>` : ""}
          </div>
        </header>
        <ul class="pl-accts">${rows.map(accountRow).join("")}</ul>
      </section>`;
    }).join("");
    if (state.account) $(".pl-acct.is-open")?.append(box);
  }
  function syncOpenButtons() {
    root.querySelectorAll("[data-pl-open]").forEach((b) => {
      const open = Number(b.dataset.plOpen) === state.account;
      b.setAttribute("aria-expanded", open ? "true" : "false");
      b.textContent = open ? "Hide details" : "Details";
      b.closest(".pl-acct")?.classList.toggle("is-open", open);
    });
  }
  function toggleEdit(id, show) {
    const wrap = root.querySelector(`#pl-edit-${id}`);
    const form = wrap?.querySelector(`[data-pl-form="${id}"]`);
    const btn = root.querySelector(`.pl-acct-actions [data-pl-edit="${id}"]`);
    if (!wrap || !form) return;
    show = show ?? !wrap.classList.contains("is-open");
    if (show && state.editing && state.editing !== id) toggleEdit(state.editing, false);
    wrap.classList.toggle("is-open", show);
    wrap.toggleAttribute("inert", !show);
    wrap.setAttribute("aria-hidden", show ? "false" : "true");
    btn?.setAttribute("aria-expanded", show ? "true" : "false");
    if (show) {
      state.editing = id;
      form.querySelector("select").focus();
    } else {
      if (state.editing === id) state.editing = 0;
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
      changed_on: field("changed_on").value || null,
    };
  }
  async function savePeriodPrice(form) {
    const msg = form.querySelector("[data-pl-msg]");
    const btn = form.querySelector("button");
    const id = form.dataset.plPeriod;
    msg.textContent = "";
    btn.disabled = true;
    try {
      await post(`/plans/account/${form.dataset.id}`, {
        period_id: Number(id), price_usd: form.elements.price_usd.value,
        period_months: Number(form.elements.period_months.value),
      });
      await load();
      $(`[data-pl-period="${id}"]`)?.closest("details").querySelector("summary").focus({ preventScroll: true });
    } catch (err) {
      msg.textContent = err.message;
      btn.disabled = false;
    }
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
      if (state.account === id && !$("[data-pl-detail]").hidden) {
        renderDetailShell();
        loadDetail();
      }
      root.querySelector(`.pl-acct-actions [data-pl-edit="${id}"]`)?.focus();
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
    $(".pl-acct.is-open").append(box);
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
    $("[data-pl-accounts]").after(box);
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
        <label>Detail from (UTC)<input type="date" name="start" value="${esc(state.start)}" required></label>
        <label>To (UTC)<input type="date" name="end" value="${esc(state.end)}" required></label>
        <button type="submit" class="btn ghost sm">Show</button>
      </form>
      <div class="pl-detail-body" data-pl-detail-body><p class="uz-empty">Loading…</p></div>`;
  }
  async function loadDetail() {
    const id = state.account;
    const body = $("[data-pl-detail-body]");
    if (!id || !body) return;
    if (detailController) detailController.abort();
    const own = (detailController = new AbortController());
    const q = new URLSearchParams();
    // Match the page range unless the account has its own dates.
    if (state.start || state.end) {
      if (state.start) q.set("start", state.start);
      if (state.end) q.set("end", state.end);
    } else {
      q.set("start", new Date(Date.now() - (state.days - 1) * DAY * 1000).toISOString().slice(0, 10));
    }
    detail = null;
    body.innerHTML = '<p class="uz-empty">Loading…</p>';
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
    box.querySelector("[data-pl-detail-body]").innerHTML = quotaBlock() + usageBlock() + cyclesBlock() + compareBlock(editable(accountById(detail.id)));
    drawQuota();
    drawDaily();
  }

  /* Quota % per window (stepped lines) over Fuse cost per hour (bars). */
  function usageLabel() {
    return detail.provider === "lyber" ? "Recorded" : "Included";
  }
  function quotaBlock() {
    const legend =
      (detail.windows || []).map((w, i) => `<span><i class="uz-dot" style="background:${cssVar(WINDOW_COLORS[i % WINDOW_COLORS.length])}"></i>${esc(w.label)} used</span>`).join("") +
      `<span><i class="uz-dot" style="background:${cssVar("--uz-s4")}"></i>${usageLabel()} value per hour</span>`;
    return `<section class="pl-block" aria-labelledby="pl-quota-title">
      <div class="pl-block-head"><div><h3 id="pl-quota-title">Quota and ${usageLabel().toLowerCase()} API value</h3><p class="uz-sub">UTC · gaps after resets or long pauses. Use arrow keys to inspect each hour.</p></div></div>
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
      gap: Math.min(spans[win.k] || Infinity, 6 * 3600),
      points: (win.points || []).filter(valid),
    }));
    const expired = (win, p, t) => t - p[0] > win.gap || (p[2] != null && t >= p[2]);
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
    let svg = `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="slider" tabindex="0" aria-valuemin="${t0}" aria-valuemax="${t1 - 1}" aria-label="${esc(`${names} quota used, and ${usageLabel().toLowerCase()} API value per hour, ${dayLabel(detail.start)} to ${dayLabel(lastDay(detail.end))}`)}">`;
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
    wins.forEach((win) => {
      let d = "";
      let prev = null;
      win.points.forEach((point) => {
        const [t, p] = point;
        const x = X(t).toFixed(1);
        const y = Y(p).toFixed(1);
        d += !prev || expired(win, prev, t) || p < prev[1] - 2 ? `M${x} ${y}h1` : `H${x}V${y}`;
        prev = point;
      });
      svg += `<path class="line" d="${d}" stroke="${win.color}"/>`;
    });
    const days = Math.round((t1 - t0) / DAY);
    const every = Math.max(1, Math.ceil(days / Math.max(2, Math.floor(plotW / 72))));
    for (let i = 0; i < days; i += every) {
      const t = t0 + i * DAY;
      svg += `<text class="axis" x="${X(t).toFixed(1)}" y="${h - 6}" text-anchor="${i ? "middle" : "start"}" aria-hidden="true">${esc(dayLabel(new Date(t * 1000).toISOString()))}</text>`;
    }
    svg += `<line class="cursor" x1="0" x2="0" y1="${top}" y2="${base}"/></svg>`;
    el.innerHTML = svg;

    const node = el.querySelector("svg");
    const cursor = node.querySelector(".cursor");
    let current = t0;
    function inspect(time) {
      const t = current = Math.max(t0, Math.min(t1 - 1, time));
      cursor.setAttribute("x1", X(t));
      cursor.setAttribute("x2", X(t));
      const parts = wins.map((win) => {
        const p = lastAtOrBefore(win.points, t);
        if (!p || expired(win, p, t)) return `${win.label}: no recent reading`;
        return `${win.label} ${pct(p[1])} at ${when(p[0], SHORT)}`;
      });
      const hour = hours.find(([ht]) => t >= ht && t < ht + 3600);
      parts.push(hour ? `${money(hour[1])} ${usageLabel().toLowerCase()} that hour` : "No recorded usage that hour");
      out.textContent = `${when(t, SHORT)} UTC · ${parts.join(" · ")}`;
      node.setAttribute("aria-valuenow", Math.floor(t));
      node.setAttribute("aria-valuetext", out.textContent);
    }
    const read = (ev) => {
      const x = ev.clientX - node.getBoundingClientRect().left;
      inspect(t0 + ((x - left) / plotW) * (t1 - t0));
    };
    node.addEventListener("pointermove", read);
    node.addEventListener("pointerdown", read);
    node.addEventListener("keydown", (e) => {
      const next = { ArrowLeft: current - 3600, ArrowRight: current + 3600, PageUp: current + DAY, PageDown: current - DAY, Home: t0, End: t1 - 1 }[e.key];
      if (next == null) return;
      e.preventDefault();
      inspect(next);
    });
    inspect(Math.max(t0, ...wins.map((win) => win.points.at(-1)?.[0] || 0), hours.at(-1)?.[0] || 0));
  }

  function cyclesTable() {
    const cycles = detail.cycles || [];
    if (!cycles.length) return '<p class="uz-empty">No quota cycles in this range.</p>';
    const shown = state.allCycles ? cycles : cycles.slice(0, CYCLES_PREVIEW);
    const rows = shown
      .map((c) => {
        const notes = [
          c.start_kind === "reset" ? `began on an early reset${num(c.reset_pct) ? ` (${pct(c.reset_pct)} given back)` : ""}` : c.start_kind === "plan" ? "began on a plan change" : "",
          c.closed ? "" : "open",
          c.rolling ? "rolling" : "",
          c.clean && c.capacity_usd == null ? "too little clean usage" : c.clean ? "" : "not counted",
          c.offsite_pct > 0 ? `${pct(c.offsite_pct)} unexplained` : "",
          c.unmetered ? `${intFmt.format(c.unmetered)} unmetered` : "",
          num(c.peak_share) ? `${share(c.peak_share)} peak` : "",
          num(c.offer_usd) >= 0.01 ? `${money(c.offer_usd)} covered by an offer` : "",
        ].filter(Boolean);
        return `<tr>
          <td>${esc(c.label)}</td>
          <td data-label="Started">${esc(when(c.start, SHORT))}</td>
          <td data-label="Last reading">${esc(when(c.end, SHORT))}</td>
          <td class="num" data-label="Used">${pct(c.pct)}</td>
          <td class="num" data-label="API value">${money(c.cost_usd)}</td>
          <td class="num" data-label="Full window">${money(c.capacity_usd)}</td>
          <td class="num" data-label="Requests">${intFmt.format(c.events || 0)}</td>
          <td class="pl-cell-notes${notes.length ? "" : " is-empty"}">${notes.length ? esc(notes.join(", ")) : '<span class="uz-quiet">—</span>'}</td>
        </tr>`;
      })
      .join("");
    const more = cycles.length > CYCLES_PREVIEW
      ? `<button type="button" class="uz-more" data-pl-more-cycles aria-expanded="${state.allCycles}">${state.allCycles ? "Show fewer" : `Show all ${cycles.length}`}</button>`
      : "";
    return `<div class="pl-scroll" role="region" aria-label="Quota cycles" tabindex="0"><table class="uz-table pl-cycle-table">
      <thead><tr><th scope="col">Window</th><th scope="col">Started</th><th scope="col">Last reading</th><th scope="col" class="num">Used</th><th scope="col" class="num">API value</th><th scope="col" class="num">Full window</th><th scope="col" class="num">Requests</th><th scope="col">Notes</th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div>${more}`;
  }
  /* The account's plans over time, once it has had more than one. */
  function planHistory() {
    const periods = detail.periods || [];
    if (periods.length < 2) return "";
    const names = periods.map((p) => {
      const tier = (data?.catalog || []).find((c) => c.id === p.plan_id);
      const name = tier ? tier.label : p.detected ? capitalize(p.detected) : "Unknown plan";
      return p.ended_at ? `${name} until ${when(p.ended_at, SHORT)}` : `${name} since ${when(p.started_at, SHORT)}`;
    });
    return `<p class="uz-sub">Plans: ${esc(names.join(", then "))}. Capacity on the account counts the current plan only.</p>`;
  }
  function cyclesBlock() {
    return `<section class="pl-block" aria-labelledby="pl-cycles-title">
      <div class="pl-block-head"><div><h3 id="pl-cycles-title">Cycles</h3><p class="uz-sub">Full overlapping cycles (UTC), not range totals. Windows can overlap. Only clean use informs capacity.</p>${planHistory()}</div></div>
      <details class="pl-fold"><summary>Review ${plural(detail.cycles.length, "cycle")}</summary><div data-pl-cycles>${cyclesTable()}</div></details>
    </section>`;
  }

  /* Fuse usage breakdown. */
  function usageBlock() {
    const u = detail.usage || {};
    const t = u.totals || {};
    const models = u.models || [];
    const tokens = tokenBreakdown(t);
    const row = (m, name) => `<tr>
        <td class="pl-cell-name">${name}</td>
        <td class="num" data-label="${USAGE_COLUMNS[0]}">${intFmt.format(m.requests || 0)}</td>
        <td class="num" data-label="${USAGE_COLUMNS[1]}" title="${intFmt.format(m.input || 0)}">${compact(m.input)}</td>
        <td class="num" data-label="${USAGE_COLUMNS[2]}" title="${intFmt.format(m.cache_read || 0)}">${compact(m.cache_read)}</td>
        <td class="num" data-label="${USAGE_COLUMNS[3]}" title="${intFmt.format(m.cache_write || 0)}">${compact(m.cache_write)}</td>
        <td class="num" data-label="${USAGE_COLUMNS[4]}" title="${intFmt.format(m.output || 0)}">${compact(m.output)}</td>
        <td class="num" data-label="${USAGE_COLUMNS[5]}">${money(m.cost_usd)}${m.unpriced ? `<small>${plural(m.unpriced, "request")} unpriced</small>` : ""}</td>
      </tr>`;
    const table = models.length
      ? `<div class="pl-scroll" role="region" aria-label="${usageLabel()} usage by model" tabindex="0"><table class="uz-table pl-models">
          <thead><tr><th scope="col">Model</th>${USAGE_COLUMNS.map((l) => `<th scope="col" class="num">${l}</th>`).join("")}</tr></thead>
          <tbody>${models.map((m) => row(m, `<span title="${esc(m.model)}">${esc(m.model || "Unknown")}</span>`)).join("")}</tbody>
          ${models.length > 1 ? `<tfoot>${row(t, "Total")}</tfoot>` : ""}
        </table></div>`
      : '<p class="uz-empty">No Fuse usage on this account in this range.</p>';
    return `<section class="pl-block" aria-labelledby="pl-usage-title">
      <div class="pl-block-head"><div><h3 id="pl-usage-title">Usage</h3><p class="uz-sub">${usageLabel()} usage at API prices${detail.provider === "lyber" ? " · included share unknown" : ""} (UTC), ${esc(dayLabel(u.start || detail.start))} to ${esc(dayLabel(lastDay(u.end || detail.end)))}</p></div></div>
      <div class="uz-stats pl-usage-stats">
        ${stat("API value", money(t.cost_usd), t.unpriced ? `${plural(t.unpriced, "request")} unpriced` : "At API prices")}
        ${stat("Requests", intFmt.format(t.requests || 0), t.requests ? `${intFmt.format(t.ok || 0)} succeeded` : "None")}
        ${stat("Tokens", compact(t.tokens), tokens)}
      </div>
      <div class="pl-block-head">
        <h4 id="pl-daily-title">Daily</h4>
        <div class="uz-seg uz-seg-sm" role="group" aria-label="Daily chart shows" data-pl-metrics>
          <button type="button" data-pl-metric="cost" aria-pressed="false">API value</button>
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
      el.innerHTML = `<p class="uz-empty">${byDay.size ? "No measured values for this metric." : "No usage recorded in this range."}</p>`;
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

  /* Provider reports beside Fuse's count. */
  const isDaily = (r) => r.source === "api" && Date.parse(r.end) - Date.parse(r.start) === DAY * 1000;
  const openDays = new Set();
  function figure(key, v) {
    if (num(v) === null) return "—";
    if (key === "cost_usd") return money(v);
    return key === "requests" ? intFmt.format(v) : compact(v);
  }
  function deltaText(p) {
    return `<span class="pl-delta${Math.abs(p) >= 5 ? " is-far" : ""}">${p > 0 && Math.round(p) ? "+" : ""}${pct(p)}</span>`;
  }
  function deltaCell(key, d, label = "") {
    if (!d || (num(d.reported) === null && num(d.fuse) === null)) return `<td class="num" data-label="${esc(label)}"><span class="uz-quiet">—</span></td>`;
    const p = num(d.pct);
    const exact = (v) => (num(v) === null ? "unknown" : key === "cost_usd" ? money(v) : intFmt.format(v));
    return `<td class="num" data-label="${esc(label)}" title="Provider ${exact(d.reported)}, Fuse ${exact(d.fuse)}">${num(d.reported) === null ? '<span class="uz-quiet">—</span>' : figure(key, d.reported)}<small>Fuse ${figure(key, d.fuse)}${p === null ? "" : " · " + deltaText(p)}</small></td>`;
  }
  function modelNote(m, key) {
    if (m.matched) return "";
    const reported = key ? num(m[key]?.reported) !== null : METRICS.some(([k]) => num(m[k]?.reported) !== null);
    if (m.ambiguous || METRICS.some(([k]) => num(m[k]?.reported) !== null && num(m[k]?.fuse) === null)) return "Ambiguous match";
    return reported ? "No matching Fuse record" : "No matching provider figure";
  }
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
    if (!counted.length) return "No comparable token counts for these days.";
    const fuse = counted.reduce((s, r) => s + num(r.totals.tokens.fuse), 0);
    const reported = counted.reduce((s, r) => s + num(r.totals.tokens.reported), 0);
    const p = (fuse * 100) / reported;
    let span = counted.length === days.length ? `Over these ${plural(days.length, "day")}` : `Over the ${plural(counted.length, "day")} the provider counted`;
    if (days.length === 1) span = `On ${dayLabel(days[0].start)}`;
    if (p > 105) return `${span}, Fuse counted ${percentText(p - 100)} more tokens than the provider.`;
    return `${span}, Fuse counted ${percentText(p)} of the provider’s token total.`;
  }
  function dayRow(r) {
    const t = r.totals || {};
    const p = through(t.tokens);
    const flag = p === null ? "" : p < 95 ? "Fuse counted fewer" : p > 105 ? "Fuse counted more" : "";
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
      <div class="pl-report-head"><h4 id="pl-days-title">Daily check</h4><span class="uz-badge">From provider</span></div>
      <p class="pl-summary">${esc(dailySummary(days))}</p>
      <div class="pl-scroll" role="region" aria-label="Daily provider figures" tabindex="0"><table class="uz-table pl-compare pl-days">
        <thead><tr><th scope="col">Day (UTC)</th><th scope="col" class="num">Requests</th><th scope="col" class="num">Tokens</th><th scope="col" class="num">Fuse / provider</th></tr></thead>
        <tbody>${days.map(dayRow).join("")}</tbody>
      </table></div>
    </article>`;
  }
  function reportHtml(r, canEdit) {
    const rows = [{ name: "Totals", cells: r.totals, note: "" }].concat((r.models || []).map((m) => ({ name: m.model, cells: m, note: modelNote(m) })));
    const shown = METRICS.filter(([k]) => rows.some((row) => num(row.cells[k]?.reported) !== null));
    const body = rows
      .map((row) => `<tr${row.name === "Totals" ? ' class="pl-total"' : ""}><th scope="row" class="pl-cell-name"><span title="${esc(row.name)}">${esc(row.name)}</span>${row.note ? `<small>${esc(row.note)}</small>` : ""}</th>${shown.map(([k, label]) => deltaCell(k, row.cells[k], label)).join("")}</tr>`)
      .join("");
    const range = `${dayLabel(r.start)} – ${dayLabel(lastDay(r.end))}`;
    return `<article class="pl-report" aria-label="${esc(`Provider figures ${range}`)}">
      <div class="pl-report-head">
        <h4>${esc(range)}</h4>
        <span class="uz-badge">${r.source === "api" ? "From provider" : "Manual"}</span>
        <span class="uz-sub">added ${esc(when(r.created_at, { month: "short", day: "numeric" }))}</span>
        ${canEdit ? `<button type="button" class="btn ghost sm" data-pl-delete-report="${r.id}">Delete</button>` : ""}
      </div>
      <p class="pl-msg" role="alert" data-pl-msg></p>
      ${shown.length
        ? `<div class="pl-scroll" role="region" aria-label="Provider report by model" tabindex="0"><table class="uz-table pl-compare">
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
    return `<details class="pl-fold">
      <summary>Add provider figures manually</summary>
      <form class="pl-report-form" data-pl-report aria-labelledby="pl-report-title">
        <p class="uz-sub" id="pl-report-title">Copy figures from the provider's usage page for the same days. Leave out fields it does not show.</p>
        <p class="pl-hint">Input excludes cache reads and writes; Prompt includes both; Tokens is total.</p>
        <div class="pl-dates">
          <label>From<input type="date" name="start" value="${esc(detail.start.slice(0, 10))}" required></label>
          <label>To<input type="date" name="end" value="${esc(lastDay(detail.end))}" required></label>
        </div>
        <fieldset class="pl-fig" data-pl-fig="totals"><legend>Totals</legend>${figuresGrid()}</fieldset>
        <div class="pl-fig-models" data-pl-models>${(names.length ? names : [""]).map((n) => modelRow(n)).join("")}</div>
        <div class="pl-actions"><button type="button" class="btn ghost sm" data-pl-add-model>Add model</button></div>
        <p class="pl-msg" role="alert" data-pl-msg></p>
        <div class="pl-actions"><button type="submit" class="btn sm">Save figures</button></div>
      </form>
    </details>`;
  }
  function compareBlock(canEdit) {
    const reports = (detail.reports || []).filter((r) => r.start < detail.end && r.end > detail.start);
    const days = reports.filter(isDaily).sort((a, b) => Date.parse(b.start) - Date.parse(a.start));
    const others = reports.filter((r) => !isDaily(r));
    const fetchable = canEdit && detail.fetchable;
    const done = state.fetched;
    state.fetched = "";
    let body = '<p class="uz-note">Each cell shows the provider figure above Fuse\'s count and delta. Gaps of 5% or more are highlighted.</p>';
    if (days.length) body += dailyCheck(days);
    body += others.map((r) => reportHtml(r, canEdit)).join("");
    if (!reports.length) {
      body = `<p class="uz-empty">No provider figures for these dates. ${fetchable ? "Fetch them from the provider or add them manually." : "Add them manually to compare with Fuse's count."}</p>`;
    }
    return `<section class="pl-block" aria-labelledby="pl-compare-title">
      <div class="pl-block-head">
        <div><h3 id="pl-compare-title">Compare with provider</h3><p class="uz-sub">Overlapping reports use their full dates and may include paid traffic. Count differences do not prove outside use.</p></div>
        ${fetchable ? '<div class="pl-actions"><button type="button" class="btn ghost sm" data-pl-fetch>Fetch from provider</button></div>' : ""}
      </div>
      <p class="pl-msg" role="alert" data-pl-fetch-msg></p>
      <p class="pl-done" role="status">${esc(done || "")}</p>
      ${body}
      ${canEdit ? reportForm() : ""}
    </section>`;
  }
  async function fetchReport(btn) {
    const id = state.account;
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
      await post(`/plans/account/${id}/reports/fetch`, { start, end }, "Could not read the provider. Try again.");
      if (state.account !== id) return;
      state.fetched = `Read provider figures for ${dayLabel(start)} to ${dayLabel(end)}.`;
      await loadDetail();
      if (state.account === id) $("[data-pl-fetch]")?.focus({ preventScroll: true });
    } catch (err) {
      if (state.account !== id) return;
      msg.textContent = err.message;
      btn.disabled = false;
      btn.textContent = "Fetch from provider";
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
    const id = state.account;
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
      await post(`/plans/account/${id}/reports`, body);
      if (state.account !== id) return;
      await loadDetail();
      if (state.account === id) $("#pl-compare-title")?.scrollIntoView({ block: "start", behavior: reduced() ? "auto" : "smooth" });
    } catch (err) {
      if (state.account !== id) return;
      msg.textContent = err.message;
      btn.disabled = false;
    }
  }
  async function deleteReport(btn) {
    const id = state.account;
    const ok = await window.fuseConfirm("Delete these provider figures?", { confirmLabel: "Delete", danger: true });
    if (!ok || state.account !== id) return;
    const msg = btn.closest(".pl-report").querySelector("[data-pl-msg]");
    msg.textContent = "";
    btn.disabled = true;
    try {
      await post(`/plans/account/${id}/reports/${btn.dataset.plDeleteReport}/delete`, {});
      if (state.account !== id) return;
      await loadDetail();
    } catch (err) {
      if (state.account !== id) return;
      msg.textContent = err.message;
      btn.disabled = false;
    }
  }

  /* —— Loading —— */
  async function paint() {
    renderChanges();
    syncTabs();
    renderCompare();
    historyData = null;
    historyController?.abort();
    const loading = showHistory();
    if (!data.totals) {
      if (state.account) closeDetail();
      return loading;
    }
    renderAccounts();
    const box = $("[data-pl-detail]");
    if (state.account && !editable(accountById(state.account))) {
      state.account = 0;
      detail = null;
      box.hidden = true;
      box.innerHTML = "";
      syncUrl();
    } else if (state.account && box.hidden && state.tab === "accounts") {
      openDetail(state.account, false);
    }
    await loading;
  }
  function fail() {
    data = null;
    $("[data-pl-changes]").hidden = true;
    const msg = '<section class="uz-panel"><p class="uz-empty">Plans could not be loaded. Try again shortly.</p></section>';
    $("[data-plans-status]").textContent = "Could not load plans";
    $('[data-pl-view="compare"]').innerHTML = msg;
    historyView.innerHTML = msg;
    const box = $("[data-pl-detail]");
    box.hidden = true;
    $("[data-pl-accounts]").after(box);
    $("[data-pl-accounts]").innerHTML = msg;
    $(".pl-accounts").hidden = true;
  }
  async function load() {
    syncPressed("[data-pl-range]", "data-days", state.days);
    syncPressed("[data-pl-units]", "data-pl-unit", state.unit);
    syncPressed("[data-pl-groups]", "data-pl-group", state.group);
    syncTabs();
    syncUrl();
    if (controller) controller.abort();
    const own = (controller = new AbortController());
    root.classList.add("is-loading");
    const accounts = state.tab === "accounts";
    if (accounts && !data?.totals) {
      $(".pl-accounts").hidden = true;
      $("[data-pl-accounts]").innerHTML = '<p class="uz-caption" role="status">Loading accounts…</p>';
    }
    try {
      const r = await fetch(`/plans.json?days=${state.days}${accounts ? "" : "&view=compare"}`, { signal: own.signal });
      if (r.status === 401) {
        location.assign("/login");
        return;
      }
      if (!r.ok) throw new Error("plans");
      const fresh = await r.json();
      if (own !== controller) return;
      if (!accounts && state.tab === "accounts") return load();
      data = fresh;
      await paint();
    } catch (err) {
      if (own !== controller || err.name === "AbortError") return;
      if (accounts && data && !data.totals) {
        $("[data-pl-accounts]").innerHTML = '<p class="uz-panel uz-empty">Could not load accounts. <button type="button" class="btn sm" data-pl-reload>Try again</button></p>';
      } else fail();
    } finally {
      if (own === controller) root.classList.remove("is-loading");
    }
  }

  $("[data-pl-tabs]").addEventListener("keydown", (e) => {
    const tabs = Array.from(e.currentTarget.querySelectorAll('[role="tab"]:not([hidden])'));
    const i = tabs.indexOf(e.target);
    const next = { ArrowLeft: (i + tabs.length - 1) % tabs.length, ArrowRight: (i + 1) % tabs.length, Home: 0, End: tabs.length - 1 }[e.key];
    if (!tabs[next]) return;
    e.preventDefault();
    tabs[next].focus();
    tabs[next].click();
  });

  $("[data-pl-model]").addEventListener("change", (e) => {
    state.model = e.target.value;
    syncUrl();
    renderCompare();
  });

  root.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b || !root.contains(b)) return;
    const ds = b.dataset;
    if (ds.plTab || ds.plTrend) {
      if (ds.plTab === state.tab) return;
      state.tab = ds.plTab || "history";
      if (ds.plTrend) {
        const t = data.tiers.find((item) => item.plan_id === Number(ds.plTrend));
        state.allHistory = Boolean(t?.historical || t?.measured_through || t?.fallback);
        if (t && state.model) {
          state.models.set(t.plan_id, state.model);
          state.meters.delete(t.plan_id);
        }
        historyData = null;
      }
      syncTabs();
      syncUrl();
      if (ds.plTab && $(".pl-bar").getBoundingClientRect().top > root.getBoundingClientRect().top + 1) {
        root.scrollIntoView({ block: "start" });
      }
      if (state.tab === "accounts" && !data?.totals) {
        load();
        return;
      }
      showHistory(Number(ds.plTrend));
      if (state.tab === "accounts" && data && state.account && editable(accountById(state.account)) && $("[data-pl-detail]").hidden) openDetail(state.account, false);
      if (state.tab === "accounts" && detail) {
        drawQuota();
        drawDaily();
      }
    } else if ("plReload" in ds) load();
    else if ("plRetry" in ds) showHistory();
    else if (ds.plJump) {
      const row = historyView.querySelector(`[data-pl-history="${Number(ds.plJump)}"]`);
      row.focus({ preventScroll: true });
      row.scrollIntoView({ block: "start" });
    } else if (ds.plWindow || ds.plSeries || "plSplit" in ds) {
      const row = b.closest("[data-pl-history]");
      const id = Number(row.dataset.plHistory);
      const meters = historyData.tiers[id];
      if ("plSplit" in ds) state.byAccount.has(id) ? state.byAccount.delete(id) : state.byAccount.add(id);
      else if (ds.plWindow) state.meters.set(id, meters[ds.plWindow].k);
      else {
        const meter = meters[row.querySelector("[data-pl-chart]").dataset.plChart];
        state.meters.set(id, meter.k);
        state.models.set(id, meter.series[ds.plSeries].model);
      }
      const tier = historyTier(id);
      row.outerHTML = historyRow(tier);
      $(`[data-pl-jump="${id}"]`).outerHTML = historyShortcut(tier);
      drawTrends([$(`[data-pl-history="${id}"]`)]);
      const pressed = ds.plWindow ? "[data-pl-window][aria-pressed=true]" : ds.plSeries ? "[data-pl-series][aria-pressed=true]" : "[data-pl-split]";
      $(`[data-pl-history="${id}"] ${pressed}`)?.focus({ preventScroll: true });
    } else if (ds.days) {
      const days = Number(ds.days);
      if (days === 0 || days === state.days && !state.start && !state.end) {
        if (state.allHistory === !days) return;
        state.allHistory = !days;
        historyData = null;
        syncTabs();
        syncUrl();
        showHistory();
        return;
      }
      state.days = days;
      state.allHistory = false;
      state.start = state.end = "";
      state.allCycles = false;
      historyData = null;
      historyController?.abort();
      if (state.account && state.tab === "accounts") loadDetail();
      load();
    } else if (ds.plGroup) {
      if (ds.plGroup === state.group || !data) return;
      state.group = ds.plGroup;
      syncUrl();
      renderCompare();
      renderHistory();
    } else if (ds.plUnit) {
      if (ds.plUnit === state.unit || !data) return;
      state.unit = ds.plUnit;
      renderCaption();
      syncUrl();
      renderCompare();
      renderHistory();
    } else if (ds.plExpand) {
      const id = Number(ds.plExpand);
      const isOpen = !state.expanded.has(id);
      isOpen ? state.expanded.add(id) : state.expanded.delete(id);
      const li = b.closest(".pl-item");
      const wrap = li?.querySelector(".pl-exp-wrap");
      b.setAttribute("aria-expanded", isOpen ? "true" : "false");
      li?.classList.toggle("is-open", isOpen);
      if (wrap) {
        wrap.toggleAttribute("inert", !isOpen);
        wrap.setAttribute("aria-hidden", isOpen ? "false" : "true");
      }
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
    if (form.matches("[data-pl-period]")) savePeriodPrice(form);
    else if (form.matches("[data-pl-form]")) savePlan(form);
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
        drawTrends();
        if (!detail || state.tab !== "accounts") return;
        drawQuota();
        drawDaily();
      }, 100);
    }).observe(root);
  }
  load();
})();
