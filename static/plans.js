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
  const isRouterPlus = (a) => a.provider === "routerplus";
  const PRICE_POINTS = [5, 10, 20, 50, 100, 200, 300, 500];
  const TOKEN_KEYS = ["input", "cache_read", "cache_write", "output"];
  const REASONS = {
    ledger: "some usage could not be attributed",
    mixed: "unlabeled requests may include paid usage",
    missing: "not all limits measured",
    coverage: "incomplete quota coverage",
    uncertain: "some request timings or counts are uncertain",
    sparse: "limited sample",
    variable: "value per window varies",
    near: "another limit may apply",
    mix: "model rates are hard to separate",
  };
  const METRICS = [["requests", "Requests"], ["input", "Input"], ["prompt", "Prompt"], ["cache_read", "Cache read"], ["cache_write", "Cache write"], ["output", "Output"], ["tokens", "Tokens"], ["cost_usd", "Cost"]];
  const USAGE_COLUMNS = ["Requests", "Input", "Cache read", "Cache write", "Output", "API value"];
  const PERIODS = [[1, "Monthly"], [3, "Every 3 months"], [6, "Every 6 months"], [12, "Yearly"]];
  // The caution views.py puts on a trend whose halves cannot be compared.
  const NOT_SHARED = "No shared plan period";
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
  let historyRequest = null;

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
  function facts(items) {
    return items.filter(Boolean).map((item) => `<span>${esc(item)}</span>`).join("");
  }
  function tokenBreakdown(t) {
    t = t || {};
    return [
      t.input ? `${compact(t.input)} in` : "",
      t.cache_read ? `${compact(t.cache_read)} cache read` : "",
      t.cache_write ? `${compact(t.cache_write)} cache write` : "",
      t.output ? `${compact(t.output)} out` : "",
    ].filter(Boolean);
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
    <header class="uz-bar pl-bar">
      <div class="uz-seg" role="tablist" aria-label="Plans sections" data-pl-tabs>
        <button type="button" role="tab" id="pl-tab-compare" aria-controls="pl-view-compare" data-pl-tab="compare" aria-selected="true" class="on">Compare <span class="uz-tab-num" data-pl-count hidden></span></button>
        <button type="button" role="tab" id="pl-tab-history" aria-controls="pl-view-history" data-pl-tab="history" aria-selected="false">History</button>
        <button type="button" role="tab" id="pl-tab-accounts" aria-controls="pl-view-accounts" data-pl-tab="accounts" aria-selected="false">Accounts <span class="uz-tab-num" data-pl-acct-count hidden></span></button>
      </div>
      <div class="uz-controls pl-controls">
        <label class="uz-select" hidden><select aria-label="Compare on one model" data-pl-model></select></label>
        <div class="uz-seg" role="group" aria-label="Group plans" data-pl-groups>
          <button type="button" data-pl-group="price" aria-pressed="true" class="on">By price</button>
          <button type="button" data-pl-group="provider" aria-pressed="false">By provider</button>
        </div>
        <div class="uz-seg" role="group" aria-label="Units" data-pl-units>
          <button type="button" data-pl-unit="usd" aria-pressed="true" class="on" title="Use at API prices">API $</button>
          <button type="button" data-pl-unit="tokens" aria-pressed="false" title="Input, cache and output tokens">Tokens</button>
        </div>
        <div class="uz-seg" role="group" aria-label="Measure over" data-pl-range>
          ${RANGES.map((d) => `<button type="button" data-days="${d}" aria-pressed="false" title="Last ${d} days">${d}d</button>`).join("")}
          <button type="button" data-days="0" aria-pressed="false" title="All retained history" hidden>All</button>
        </div>
      </div>
    </header>
    <div class="pl-how">
      <p class="uz-sub" data-plans-status aria-live="polite">Loading plans…</p>
      <p class="pl-keys" data-pl-keys></p>
      <details class="pl-fold" data-pl-how hidden><summary>How this is estimated</summary><ul></ul></details>
    </div>
    <div data-pl-changes hidden></div>
    <div class="pl-view" id="pl-view-compare" role="tabpanel" aria-labelledby="pl-tab-compare" data-pl-view="compare"></div>
    <div class="pl-view" id="pl-view-history" role="tabpanel" aria-labelledby="pl-tab-history" data-pl-view="history" hidden></div>
    <div class="pl-view" id="pl-view-accounts" role="tabpanel" aria-labelledby="pl-tab-accounts" data-pl-view="accounts" hidden>
      <section class="pl-accounts" aria-labelledby="pl-accounts-title">
        <h2 id="pl-accounts-title" class="visually-hidden">Account overview</h2>
        <div class="uz-stats" data-pl-sum></div>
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
    return `<div class="uz-stat"><p class="uz-stat-top"><span>${esc(label)}</span></p><p class="uz-stat-value">${value}</p><p class="uz-stat-sub facts">${facts(sub)}</p></div>`;
  }

  /* —— Plan metrics —— */
  function measuredTiers() {
    return (data.tiers || []).filter((t) => Object.keys(t.by_window || {}).length);
  }
  function passAllowance(plan) {
    const amount = plan.published_monthly_usd;
    return `${amount == null ? "" : `Published allowance: ${perMonth(amount)} for `}DeepSeek V4.1 Flash 1214 only.`;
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
        if (isRouterPlus(a) || NO_PLAN.has(a.plan.detected) || !(data.catalog || []).some((c) => c.provider === a.provider)) return;
        out.push({ plan_id: `account-${a.id}`, provider: a.provider, provider_label: a.provider_label, label: "plan not set", monthly_usd: null, confirmed: true, waiting: true, unset: true });
        return;
      }
      if (measured.has(id) || out.some((t) => t.plan_id === id)) return;
      const c = (data.catalog || []).find((x) => x.id === id);
      out.push({ plan_id: id, provider: a.provider, provider_label: a.provider_label, label: c ? c.label : a.plan.label,
        monthly_usd: c ? c.monthly_usd : null, published_monthly_usd: a.plan.published_monthly_usd, confirmed: c ? c.confirmed : true, waiting: true });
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
  function byWindow(a, b) {
    const at = (k) => (VIEW_ORDER.includes(k) ? VIEW_ORDER.indexOf(k) : VIEW_ORDER.length);
    return at(a) - at(b) || a.localeCompare(b);
  }
  function windowKeys(t) {
    const keys = Object.keys(t.selected?.windows || t.by_window || {});
    // A model meter can already bind its parent window. Keep both raw rates in the drawer.
    return keys.filter((k) => !t.selected || !k.startsWith("m:") || !keys.some((other) =>
      !other.startsWith("m:") && t.windows[k]?.span && t.windows[k].span === t.windows[other]?.span
      && usable(t.selected, k) === usable(t.selected, other)
    )).sort(byWindow);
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
  function indirect(t) {
    return Boolean(t.historical || t.measured_through);
  }
  function weak(w) {
    return w?.confidence !== "high" || w.limited || w.rolling;
  }
  function rough(t, what, model = t.selected) {
    if (indirect(t)) return true;
    if (what === "month") return (model || t).limited || (model || t).confidence !== "high";
    return weak((model?.windows || t.by_window)?.[what]);
  }
  function estimateStatus(t, detail = false) {
    const { confidence, limited, reasons = [], binding = [] } = t.selected || t;
    const why = Object.keys(REASONS).filter((key) => reasons.includes(key)).map((key) => REASONS[key]);
    if (!detail) {
      if (confidence !== "low" && !limited) return "";
      return why.length ? capitalize(why[0]) : confidence === "low" ? "Low confidence" : "";
    }
    const labels = { "5h": "5-hour", "1d": "daily", "7d": "weekly", "30d": "monthly", plan: "plan", model: "model-specific" };
    const limits = binding.map((key) => labels[key] || key);
    const basis = limits.length ? `Monthly estimate set by the ${limits.join(" and ")} limit${limits.length > 1 ? "s" : ""}. ` : "";
    return `${basis}${capitalize(confidence)} confidence${why.length ? ": " + why.join("; ") : ""}`;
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
    $("[data-pl-groups]").hidden = state.tab === "accounts";
    $("[data-pl-units]").hidden = state.tab === "accounts";
    $('[data-days="0"]').hidden = !historical;
    $("[data-pl-model]").parentElement.hidden = state.tab !== "compare" || !$("[data-pl-model]").options.length;
    syncPressed("[data-pl-range]", "data-days", historical && state.allHistory ? 0 : state.days);
    if (data) renderCaption();
  }

  function renderCaption() {
    const nPlans = measuredTiers().length;
    $("[data-pl-count]").textContent = String(nPlans);
    $("[data-pl-count]").hidden = !nPlans;
    const usd = state.unit === "usd";
    const passOnly = !nPlans && data.accounts.length > 0 && data.accounts.every(isRouterPlus);
    if (passOnly && state.tab === "compare") $("[data-pl-units]").hidden = true;
    $("[data-plans-status]").textContent = {
      compare: passOnly ? "RouterPlus list prices and published allowances" : `Estimated ${usd ? "API value" : "tokens"} per month at full use`,
      history: `${usd ? "API value" : "Tokens"} per full window, recent against earlier (UTC)`,
      accounts: `Included use at API prices, last ${data.days} days`,
    }[state.tab];
    const keys = [];
    if (state.tab === "history") keys.push('<i class="pl-key-dot"></i>Estimate', '<i class="pl-key-dot is-open"></i>Provisional', '<i class="pl-key-avg"></i>Average');
    if (state.tab === "compare" && nPlans) {
      if (usd) keys.push('<i class="pl-key-tick"></i>Monthly list price');
      keys.push("≈ Less certain or historical estimate");
    }
    $("[data-pl-keys]").innerHTML = keys.map((key) => `<span class="pl-key">${key}</span>`).join("");
    const how = $("[data-pl-how]");
    how.hidden = passOnly;
    how.querySelector("ul").innerHTML = howLines().map((line) => `<li>${line}</li>`).join("");
  }

  function howLines() {
    const shift = pct((historyData?.threshold ?? 0.15) * 100);
    const mixed = [...data.tiers, ...data.accounts].some((t) => MIXED_BILLING.includes(t.provider));
    const changes = !data.accounts.length ? [] : [
      `Fuse logs a capacity change when API value and tokens per full window both shift by at least 15% for comparable work on one account, over at least 24 hours.${data.accounts.some((a) => a.changes?.length) ? "" : " None confirmed yet."}`,
    ];
    if (mixed) changes.push("Fuse excludes known paid requests. Unlabeled requests on NanoGPT, OpenCode Go or Lyber may include paid usage. Fuse does not check these providers for capacity changes.");
    if (state.tab === "accounts") return [
      "Included use is what Fuse recorded on the plan, at API prices. It is not money saved.",
      "Utilization is the current period’s pace over a month, against what the plan could deliver in one.",
      "Early resets and limited-time offers count as bonus use, not plan value.",
      "Cost and capacity totals leave out disabled accounts. Included use counts them.",
      "≈ marks limited or variable data.",
      ...changes,
    ];
    if (state.tab === "history") return [
      "A dot estimates a full window from the use measured up to that UTC date. It can cover several days.",
      "Open dots can still change. A faint line crosses days without an estimate, not days without use.",
      "The change compares the earlier and recent halves of the range, weighted by quota used, with at least two measured days in each.",
      "It is an observed change, not a confirmed plan change. “No change” means 0% measured, not that limits stayed the same. “Not comparable” means the halves share no plan period.",
      `Color marks a change of at least ${shift}. Shading marks ±${shift} around the average, not a confidence interval.`,
      `“All models” includes mixed use. A model’s row is what a full window buys on that model alone, ${admin ? "across accounts" : "on accounts you own"}.`,
      "Prices, model mix, cache use and use outside Fuse all move estimates. New prices can change past ones. Tokens include cache reads and writes.",
      "≈ marks limited or variable data. Each cycle needs at least 5% of clean quota use.",
      "Early resets add no plan value. An offer rate on a dot is what was adjusted, not what applied all day.",
      ...(data.accounts.length ? ["By account shows each plan period on the same dates and scale. A list price alone never marks an account as paid: set the price paid there."] : []),
      ...changes,
    ];
    const tiers = measuredTiers();
    return [
      "Fuse compares recorded use with the quota it took, then scales it to a full month. Bonus resets and offers are left out.",
      "API value is what that use would cost at API prices. It is not money saved. Tokens include cache reads and writes.",
      "“Observed mix” is each plan’s own workload. Models, prompt lengths and caching differ between plans.",
      "Bars share one scale within a group, or across all plans when a model is picked.",
      "Confidence is separate for each window. Below 80% matched quota, that window has low confidence. Even matched requests can have uncertain timing or incomplete counts.",
      "The tightest limit sets the month. A weaker limit affects monthly confidence only if it could change the result. Unused model limits don’t count.",
      ...(tiers.some((t) => t.historical || t.measured_through || t.fallback) ? ["Historical figures use earlier measurements, not current ones."] : []),
      ...([...tiers, ...waitingPlans()].some((t) => !t.confirmed) ? ["An admin can confirm or edit list prices in Admin, Pricing."] : []),
      ...changes,
    ];
  }
  function renderChanges() {
    const el = $("[data-pl-changes]");
    const entries = data.accounts.flatMap((a) => (a.changes || []).map((e) => ({ a, e })))
      .sort((x, y) => y.e.recorded - x.e.recorded);
    el.hidden = !entries.length;
    if (!entries.length) return;
    const open = el.querySelector("details")?.open;
    const date = (t) => esc(when(t, { year: "numeric", month: "short", day: "numeric" }));
    const change = (e) => `<b class="${e.percent > 0 ? "pl-done" : "pl-flag"}">${e.percent > 0 ? "+" : "−"}${Math.abs(e.percent)}%</b>`;
    const burn = (e) => {
      const rate = (e.tokens[0] / e.tokens[1] - 1) * 100;
      return `Quota used ${Math.abs(rate).toFixed(1)}% ${rate > 0 ? "faster" : "slower"} for the same tokens`;
    };
    const [{ a, e }] = entries;
    el.innerHTML = `<details class="uz-panel pl-changes"${open ? " open" : ""}>
      <summary><span>Capacity changes <span class="uz-tab-num">${entries.length}</span></span><span class="facts"><span>${esc(a.provider_label)} ${esc(e.plan)}</span><span>${esc(e.label)} ${change(e)}</span><span>${date(e.recorded)}</span></span></summary>
      <p class="pl-note">Estimates for single accounts over all dates, not announced plan changes.</p>
      <ol>${entries.map(({ a, e }) => `<li>
        <div><strong>${esc(a.provider_label)} ${esc(e.plan)}, ${esc(e.label)}</strong> ${change(e)}<br>${esc(a.name)}</div>
        <div>${money(e.usd[0])} → ${money(e.usd[1])} per window<br>${compact(e.tokens[0])} → ${compact(e.tokens[1])} tokens<br>${burn(e)}</div>
        <div>Logged ${date(e.recorded)}<br>${plural(e.baseline, "sample")} before, ${e.samples} after (${plural(e.requests, "request")})</div>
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
    if ([base, t].some((p) => !p.confirmed || rough(p, "month") || !modelMonth(p.selected))) return "";
    return `Est. ${ratioText(modelMonth(t.selected) / modelMonth(base.selected))} the volume of ${base.label} for ${ratioText(t.monthly_usd / base.monthly_usd)} the list price`;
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
  /* One table per plan: what a full window and a full month buy on the observed
     mix and on each model, then what the figures rest on. */
  function planTable(t) {
    const models = t.models || [];
    const mix = t.by_window || {};
    const wins = t.windows || {};
    const keys = [...new Set([mix, wins, ...models.map((m) => m.windows)].flatMap(Object.keys))].sort(byWindow);
    const source = (k) => mix[k] || wins[k] || models.find((m) => m.windows[k]).windows[k];
    const label = (k) => shortWindowName(k, source(k).label) + (source(k).rolling ? " (rolling)" : "");
    const cell = (title, value, sub = "") => `<td class="num${value === "" ? " is-empty" : ""}" data-label="${esc(title)}">${value}${sub ? `<small>${sub}</small>` : ""}</td>`;
    // The picked unit first, the other one under it.
    const observed = (title, approximate, usd, tokens) => {
      const values = [num(usd) === null ? "" : dollars(usd), tokens ? compact(tokens) + (state.unit === "tokens" ? "" : " tokens") : ""];
      if (state.unit === "tokens") values.reverse();
      const [value = "—", sub] = values.filter(Boolean).map((v) => (approximate ? "≈" : "") + v);
      return cell(title, value, sub);
    };
    const model = (title, approximate, value, raw = null) => {
      const prefix = approximate ? "≈" : "";
      return cell(title, value === null ? "—" : prefix + measureText(value, "month"),
        raw !== null && raw !== value ? `${prefix}${measureText(raw, "month")} uncapped` : "");
    };
    const basis = (name, read, month = "") => {
      const cells = keys.map((k) => (wins[k] ? read(wins[k]) : null));
      return cells.every((v) => v === null) ? "" : `<tr><th scope="row">${name}</th>${keys.map((k, i) => cell(label(k), cells[i] ?? "—")).join("")}${cell("Month", month)}</tr>`;
    };
    return `<div class="pl-scroll pl-by-model" role="region" aria-label="Estimates by window and model" tabindex="0"><table class="uz-table">
      <thead><tr><th scope="col">Full window</th>${keys.map((k) => `<th scope="col" class="num">${esc(label(k))}</th>`).join("")}<th scope="col" class="num">Month</th></tr></thead>
      <tbody><tr><th scope="row">Observed mix</th>
        ${keys.map((k) => {
          const w = mix[k] || wins[k];
          return w ? observed(label(k), indirect(t) || weak(w), w.usd, tokenTotal(w.tokens)) : cell(label(k), "—");
        }).join("")}${observed("Month", rough(t, "month", null), t.possible_usd, tokenTotal(t.possible_tokens))}</tr>
      ${models.map((m) => `<tr><th scope="row">${esc(m.model)}${capped(m) ? `<small>${share(m.share)} weekly cap</small>` : ""}</th>
        ${keys.map((k) => model(label(k), rough(t, k, m), usable(m, k), num(m.windows[k]?.[state.unit]))).join("")}${model("Month", rough(t, "month", m), modelMonth(m))}</tr>`).join("")}</tbody>
      <tbody class="pl-basis">
        ${basis("Observed mix confidence", (w) => esc(capitalize(w.confidence)), t.possible_usd == null ? "—" : esc(capitalize(t.confidence)))}
        ${basis("Tokens read from cache", (w) => { const total = tokenTotal(w.tokens); return total && w.tokens.cache_read != null ? share(w.tokens.cache_read / total) : null; })}
        ${basis("API value from prompts ≥272k", (w) => (w.long_share == null ? null : share(w.long_share)))}
        ${basis("Lowest estimate, not guaranteed", (w) => (w.min_tokens == null ? null : `${compact(w.min_tokens)} tokens`))}
        ${admin ? basis("Days measured", (w) => w.sample_days ?? null) : ""}
        ${admin ? basis("Quota matched to requests", (w) => w.matched_share == null ? null : share(w.matched_share)) : ""}
        ${admin ? basis("Uncertain share of matched quota", (w) => w.uncertain_share == null ? null : share(w.uncertain_share)) : ""}
        ${admin ? basis("Full windows sampled", (w) => w.pct_measured == null ? null : (w.pct_measured / 100).toFixed(2)) : ""}
      </tbody>
    </table></div>`;
  }

  function rowDrawer(t, base, open) {
    const wins = Object.entries(t.windows || {});
    const lines = [];
    const status = measure(t, "month") === null ? "" : estimateStatus(t, true);
    if (t.peak_factor) lines.push(`Off-peak figures. Peak hours use ${t.peak_factor}× the quota for the same work.`);
    if (!(t.models || []).length) lines.push("No single-model estimate from accounts visible to you.");
    if (t.published && base && base.plan_id !== t.plan_id && base.provider === t.provider) {
      const pubBits = Object.keys(t.published)
        .filter((k) => num(t.published[k]) && num(base.published?.[k]))
        .map((k) => `${shortWindowName(k, k)} ${ratioText(t.published[k] / base.published[k])}`);
      if (pubBits.length) lines.push(`${t.provider_label} publishes these limits against ${base.label}: ${pubBits.join(", ")}.`);
    }
    const tokens = tokenBreakdown(t.possible_tokens);

    // Admin-only measurement metadata (already gated on the server via _DONOR_FIELDS).
    const adminBits = [];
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
        .map(([m, c]) => `${m} ${share(c / mixTotal)}`);
      const spread = longest?.[1]?.spread;
      adminBits.push(
        t.accounts ? plural(t.accounts, "account") : "",
        totalCycles ? plural(totalCycles, "clean cycle") : "",
        spread ? `${longest[1].label} cycles, middle half ${dollars(spread[0])}–${dollars(spread[1])}` : "",
        topModels.length > 1 ? `Models ${topModels.join(", ")}` : "",
      );
    }

    return `<div class="pl-exp-wrap" id="pl-exp-${t.plan_id}"${open ? "" : ' aria-hidden="true" inert'}><div class="pl-exp-inner"><div class="pl-exp">
      ${status ? `<p class="pl-note">${esc(status)}.</p>` : ""}
      ${planTable(t)}
      <div class="pl-exp-foot">
        <div class="pl-exp-meta">
          ${lines.map((line) => `<p>${esc(line)}</p>`).join("")}
          ${tokens.length ? `<p class="facts"><span>Monthly tokens at full use</span>${facts(tokens)}</p>` : ""}
          ${adminBits.length ? `<p class="facts">${facts(adminBits)}</p>` : ""}
        </div>
        <button type="button" class="btn ghost sm" data-pl-trend="${t.plan_id}">History</button>
      </div>
    </div></div></div>`;
  }

  function planRow(t, top, { showProvider, base }) {
    const title = `${showProvider ? `<i class="uz-dot" style="background:${providerColor(t.provider)}"></i>` : ""}
      <b>${esc(showProvider ? planName(t) : t.label)}</b>
      <span class="pl-item-price">${perMonth(t.monthly_usd)}</span>`;
    if (t.waiting) {
      const note = isRouterPlus(t) ? passAllowance(t) : t.unset ? "Pick its plan under Accounts to compare it"
        : t.provider === "lyber" ? "Balance combines included and paid credits"
        : ["mimo", "devin"].includes(t.provider) ? "No quota meter reported" : "Not enough reliable quota data";
      return `<li class="pl-item is-waiting">
        <span class="pl-item-title">${title}</span>
        <p class="pl-item-wait">${esc(note)}</p>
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
    const prior = t.fallback;
    const priorModel = prior && t.selected && prior.models?.find((model) => model.model === t.selected.model);
    const previous = !prior?.measured_through || m !== null ? null : t.selected
      ? (priorModel ? modelMonth(priorModel) : null) : measure(prior, "month");
    const status = m === null ? "" : estimateStatus(t);
    const limited = (t.selected || t).limited;
    const caveats = [
      t.historical || t.measured_through ? `Historical${t.measured_through ? " through " + trendDate(t.measured_through.slice(0, 10)) : ""}` : "",
      !t.confirmed && t.monthly_usd != null ? "Unconfirmed price" : "",
      m === null ? "No current monthly estimate" : limited ? status : "",
      previous === null ? "" : `Historical ≈${measureText(previous, "month")}/mo through ${trendDate(prior.measured_through.slice(0, 10))}`,
    ].filter(Boolean);
    const cap = t.selected && capped(t.selected) ? `${share(t.selected.share)} weekly cap` : "";
    const per1Text = per1 === null ? "—" : state.unit === "usd" ? ratioText(per1) : compact(per1);

    return `<li class="pl-item${open ? " is-open" : ""}">
      <button type="button" class="pl-item-btn" data-pl-expand="${t.plan_id}" aria-expanded="${open}" aria-controls="pl-exp-${t.plan_id}">
        <div class="pl-item-id">
          <span class="pl-item-title">${title}</span>
          <span class="pl-item-sub${showProvider ? " has-dot" : ""}">
            ${winChips.join("")}
            ${range ? `<span title="The same quota buys more on some models">${esc(range)}</span>` : ""}
            ${facts([step, cap, limited ? "" : status])}
            ${caveats.map((text) => `<span class="pl-flag">${esc(text)}</span>`).join("")}
          </span>
        </div>
        <div class="pl-item-bar">${barHtml(t, m, top)}</div>
        <div class="pl-item-val">${m === null ? '<span class="pl-val-muted">—</span>' : `<b class="pl-val-num">${isRough ? "≈" : ""}${measureText(m, "month")}</b><small>/mo</small>`}</div>
        <div class="pl-item-mult" title="Estimated ${state.unit === "usd" ? "API value" : "tokens"} per $1 of list price">${per1Text}<small> per $1</small></div>
        <svg class="pl-chev" viewBox="0 0 12 12" aria-hidden="true"><path d="M4.5 2.5 8 6l-3.5 3.5" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/></svg>
      </button>
      ${rowDrawer(t, base, open)}
    </li>`;
  }

  function planGroups(rows) {
    if (state.group === "price") {
      const points = [...new Set(rows.map((t) => pricePoint(t.monthly_usd)))].sort((a, b) => (a ?? Infinity) - (b ?? Infinity));
      return points.map((point) => ({
        title: point === null ? "Unpriced" : `Around $${point}/mo`,
        provider: null,
        rows: rows.filter((t) => pricePoint(t.monthly_usd) === point).sort(byPrice),
      }));
    }
    return [...new Set(rows.map((t) => t.provider))]
      .map((p) => {
        const items = rows.filter((t) => t.provider === p).sort(byPrice);
        return { title: items[0].provider_label, provider: p, rows: items };
      })
      .sort((a, b) => b.rows.length - a.rows.length || a.title.localeCompare(b.title));
  }

  function groupTitle(g) {
    return `<div class="pl-group-title">${g.provider ? `<i class="uz-dot" style="background:${providerColor(g.provider)}"></i>` : ""}<h2>${esc(g.title)}</h2></div>`;
  }
  function renderCompare() {
    if (state.tab !== "compare" || !data) return;
    const el = $('[data-pl-view="compare"]');
    const tiers = measuredTiers();
    const picker = $("[data-pl-model]");
    const names = [...new Set(tiers.flatMap((t) => (t.models || []).map((m) => m.model)))].sort();
    if (state.model && !names.includes(state.model)) names.push(state.model);
    picker.innerHTML = names.length ? `<option value="">Observed mix</option>${names.map((name) => `<option value="${esc(name)}">${esc(name)}</option>`).join("")}` : "";
    picker.value = state.model;
    picker.parentElement.hidden = !names.length || state.tab !== "compare";
    const rows = state.model ? tiers.map((t) => ({ ...t, selected: t.models?.find((m) => m.model === state.model) })).filter((t) => t.selected) : [...tiers, ...waitingPlans()];
    if (!rows.length) {
      el.innerHTML = `<p class="uz-panel uz-empty">${state.model
        ? `No visible estimate for ${esc(state.model)}. Try another range or Observed mix.`
        : data.accounts.some(isRouterPlus) ? "If you have a RouterPlus Pass, select it under Accounts."
        : "No plans yet. One appears once Fuse has read a subscription’s quota and seen use on it."}</p>`;
      return;
    }

    const byPriceMode = state.group === "price";
    const scale = state.model ? groupScaleTop(rows) : null;
    el.innerHTML = planGroups(rows).map((g, idx) => {
      const measuredInGroup = g.rows.filter((t) => !t.waiting && measure(t, "month") !== null);
      const top = scale ?? groupScaleTop(measuredInGroup);
      const base = !byPriceMode ? measuredInGroup[0] || null : null;
      const head = idx === 0 && tiers.length
        ? `<div class="pl-col-labels" aria-hidden="true"><span>${state.unit === "tokens" ? "Tokens" : "API value"} / mo</span><span>Per $1</span><span></span></div>`
        : "";
      return `<section class="uz-panel pl-group-card">
        <header class="pl-group-head">${groupTitle(g)}${head}</header>
        <ul class="pl-list">
          ${g.rows.map((t) => planRow(t, top, {
            showProvider: byPriceMode,
            base,
          })).join("")}
        </ul>
      </section>`;
    }).join("");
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
    <p class="pl-hint">Per billing period. 0 means complimentary. If blank, cost totals use the list price.</p>`;
  }

  function historyPeriod(p, model, index) {
    const account = accountById(p.account_id);
    const series = p.series.find((s) => s.model === model);
    const status = p.price_usd === null ? "Price unknown" : p.price_usd === 0 ? "Complimentary" : `Paid ${perMonth(p.monthly_usd)}`;
    const dates = p.start ? `${trendDate(p.start.slice(0, 10))} – ${p.end ? trendDate(p.end.slice(0, 10)) : "present"}` : "";
    const period = p.end && p.start?.slice(0, 10) === p.end.slice(0, 10)
      ? `${trendDate(p.start.slice(0, 10))}, ${p.start.slice(11, 16)}–${p.end.slice(11, 16)} UTC` : dates;
    return `<section class="pl-period">
      <div class="pl-block-head"><strong>${esc(account?.name || `Account ${p.account_id}`)}</strong>
        <span class="pl-period-price">${esc(status)}</span></div>
      <div class="pl-block-head"><small>${esc(period)}</small>
        ${series ? `<span class="facts"><span>${plural(series.cycles || p.cycles, "cycle")}</span><span>Average <b>${series.confidence === "high" ? "" : "≈"}${esc(trendValue(series[state.unit]))}</b></span></span>` : ""}</div>
      ${p.period_id && editable(account) ? `<details class="pl-fold"><summary>${p.price_usd === null ? "Set" : "Edit"} price paid</summary>
        <form class="pl-edit" data-pl-period="${p.period_id}" data-id="${p.account_id}">
          ${priceFields(p.price_usd, p.period_months)}
          <p class="pl-hint">Applies to this whole period. If the price changed partway, use Edit plan under Accounts and set the change date.</p>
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
    const { signal, notes } = trendSignal(selected);
    return `<button type="button" data-pl-jump="${t.plan_id}"><span>${esc(planName(t))}</span>${signal}<small class="facts">${facts([shortWindowName(meter.k, meter.label), selected.model || "All models", ...notes])}</small></button>`;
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
    const hint = alternative ? `Select ${shortWindowName(alternative.k, alternative.label)} for individual models.` : "No single-model estimate.";
    const options = series.map((s, i) => {
      const v = s[state.unit];
      return `<button type="button" class="pl-series" data-pl-series="${i}" aria-pressed="${s === selected}">
        <span>${esc(s.model || "All models")}${s.model ? `<small class="facts">${facts([plural(s.cycles, "cycle"), capped(s) ? `${share(s.share)} cap` : ""])}</small>` : ""}</span>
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
    if (notes.includes(NOT_SHARED)) return { signal: '<b class="pl-insufficient">Not comparable</b>', notes };
    const p = num(t?.percent);
    if (p === null || num(t.before) === null || num(t.after) === null) return { signal: '<b class="pl-insufficient">Not enough data</b>', notes };
    if (series.confidence === "low" && !notes.includes("Limited evidence")) notes.push("Limited evidence");
    if (p === 0) return { signal: "<b>No change</b>", notes };
    const change = `${p > 0 ? "↑" : "↓"} ${Math.abs(p)}%`;
    if (Math.abs(p) < historyData.threshold * 100) return { signal: `<b>${change}</b>`, notes };
    return { signal: `<b class="pl-shift ${p > 0 ? "pl-done" : "pl-flag"}">${change}</b>`, notes };
  }

  function trendSummary(series, mixed) {
    const t = series.trend?.[state.unit];
    const heading = `<p class="uz-sub facts">${facts([plural(series.points.length, "observation"), mixed])}</p>`;
    const cap = capped(series) ? `<p class="pl-note warn">Shown for a full window. This model can use at most ${share(series.share)} of it.</p>` : "";
    const { signal, notes } = trendSignal(series);
    if (!t || num(t.before) === null || num(t.after) === null) {
      return `${heading}${cap}<p class="pl-note facts"><span>${signal}</span>${facts(notes)}</p>`;
    }
    const other = num(series.trend[state.unit === "usd" ? "tokens" : "usd"]?.percent);
    const context = other === null || notes.includes(NOT_SHARED) ? "" : `${state.unit === "usd" ? "Tokens" : "API value"} ${other > 0 ? "+" : ""}${other}%`;
    const dates = (a, b) => a === b ? trendDate(a) : `${a.slice(0, 4) === b.slice(0, 4) ? dayLabel(a) : trendDate(a)} – ${trendDate(b)}`;
    const value = state.unit === "usd" ? money : (v) => intFmt.format(Math.round(v));
    const period = (name, v, a, b) => `<div>${name} <b>${esc(value(v))}</b><small>${esc(dates(a, b))}</small></div>`;
    return `${heading}${cap}<div class="pl-trend-change">
      <div>${signal}<small>${context}</small></div>
      ${period("Earlier", t.before, t.from, lastDay(t.split))}${period("Recent", t.after, t.split, t.through)}
      ${notes.length ? `<p class="pl-note warn facts">${facts(notes)}</p>` : ""}
    </div>`;
  }

  function drawTrend(el, series, label, mixed, startDay, max) {
    const width = Math.floor(el.clientWidth);
    if (width < 120) return;
    const { points } = series;
    const summary = trendSummary(series, mixed);
    if (!points.length) {
      el.innerHTML = `${summary}<p class="uz-sub">${series.model ? "Not enough use on this model alone to plot. The estimate also draws on mixed use." : "Too little quota use to plot."}</p>`;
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
      const adjustment = factor === 0 ? "Mixed offer rates, normalized" : factor > 1 ? `${factor}× offer, normalized` : "";
      const value = money(p.usd), tokens = `${compact(p.tokens)} tokens`;
      const sample = p.measured_pct != null ? `${p.measured_pct}% quota sampled` : "";
      const notes = [sample, p.cache_share != null ? `${share(p.cache_share)} cache reads` : "", adjustment].filter(Boolean);
      out.innerHTML = `<span>Through ${esc(trendDate(p.day))}${p.open ? " (provisional)" : ""}</span>
        <strong>${esc(unit === "usd" ? value : tokens)}</strong> <span>${esc(unit === "usd" ? tokens : value)}</span>
        ${notes.length ? `<small class="facts">${facts(notes)}</small>` : ""}`;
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
    renderCaption();
    const rows = Object.keys(historyData.tiers).map((id) => historyTier(Number(id))).filter(Boolean);
    if (!rows.length) {
      historyView.innerHTML = `<p class="uz-panel uz-empty">${data.accounts.length && data.accounts.every(isRouterPlus)
        ? "RouterPlus doesn’t report quota windows. See Accounts for Pass usage."
        : state.allHistory ? "No quota measurements yet. A window needs at least 5% of clean quota use."
        : "No quota measurements in this range. Try All."}</p>`;
      return;
    }
    const groups = planGroups(rows);
    historyView.innerHTML = `<nav class="pl-overview" aria-label="Plan trends across accounts">${groups.flatMap((g) => g.rows.map(historyShortcut)).join("")}</nav>`
      + groups.map((g) => `<section class="uz-panel pl-group-card"><header class="pl-group-head">${groupTitle(g)}</header>${g.rows.map(historyRow).join("")}</section>`).join("");
    drawTrends();
  }

  function resetHistory() {
    historyController?.abort();
    historyRequest = null;
    historyData = null;
  }

  async function fetchHistory() {
    const own = (historyController = new AbortController());
    historyView.innerHTML = '<p class="uz-caption">Loading history…</p>';
    try {
      const r = await fetch(`/plans/history.json?days=${state.allHistory ? 0 : state.days}`, { signal: own.signal });
      if (own.signal.aborted) return;
      if (r.status === 401) return location.assign("/login");
      if (!r.ok) throw new Error("history");
      return await r.json();
    } catch (err) {
      if (err.name !== "AbortError") return null;
    }
  }

  async function showHistory(id) {
    if (state.tab !== "history" || !data) return;
    if (!historyData) {
      const request = historyRequest ??= fetchHistory();
      // History needs the matching plan catalog to render, not to start loading.
      if (data.days !== state.days) return;
      const fresh = await request;
      if (historyRequest !== request) return;
      historyRequest = null;
      if (fresh === null) historyView.innerHTML = '<p class="uz-panel uz-empty">Could not load history. <button type="button" class="btn sm" data-pl-retry>Try again</button></p>';
      if (!fresh) return;
      historyData = fresh;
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
    if (!accounts.length) return;
    // Totals leave disabled accounts out; the value used still counts them.
    const active = accounts.filter((a) => !a.disabled && (!isRouterPlus(a) || a.plan.plan_id));
    const priced = active.filter((a) => num(a.month.cost_usd) !== null).length;
    const listPrices = active.filter((a) => a.plan.price_source === "list").length;
    const measured = active.filter((a) => num(a.month.possible_usd) !== null);
    const util = num(t.utilization);
    const off = accounts.filter((a) => a.disabled).length;
    const included = accounts.filter((a) => a.month.realized_usd != null);
    const partial = accounts.some((a) => a.month.unpriced || a.unmetered_share || a.month.reasons.some((r) => r === "ledger" || r === "mixed"));
    el.innerHTML = [
      stat("Monthly cost", priced ? money(t.cost_usd) : active.length ? "No prices yet" : "No active plans", [
        !active.length ? "" : priced === active.length ? plural(priced, "active account") : `${priced} of ${plural(active.length, "active account")} priced`,
        listPrices ? `${listPrices} at list price` : "",
      ]),
      t.published_monthly_usd ? stat("Published Pass allowance", perMonth(t.published_monthly_usd), ["Active RouterPlus keys"]) : "",
      measured.length ? stat("Est. monthly API value at full use", money(t.possible_usd), [
        measured.length < active.length ? `${measured.length} of ${active.length} measured` : "",
        util === null ? "" : `${share(util)} est. utilization`,
      ]) : "",
      stat("Included API value", included.length ? money(t.realized_usd) : "Unknown", [
        included.length < accounts.length ? `${included.length} of ${plural(accounts.length, "account")} measured`
          : off ? `Includes ${plural(off, "disabled account")}` : "",
        partial ? "Partial or uncertain" : "",
      ]),
    ].join("");
  }
  // One row per metered group ("claude_gpt:7d"), shortest window first.
  function quotaGroup(w) {
    return w.k.startsWith("m:") ? "" : w.k.slice(0, Math.max(0, w.k.lastIndexOf(":")));
  }
  function quotaLine(w) {
    const stale = w.stale || (w.reset_at && w.reset_at * 1000 <= Date.now());
    const p = stale ? null : num(w.pct);
    const fill = Math.max(0, Math.min(100, p || 0));
    const bits = facts([stale ? "" : resetText(w.reset_at), w.rolling ? "rolling" : "", w.capacity ? `Est. ${w.capacity.limited ? "≈" : ""}${dollars(w.capacity.usd)} at 100%` : ""]);
    return `<div class="pl-q">
      <span class="pl-q-name">${esc(w.label)}</span>
      ${p === null ? "" : `<span class="pl-meter${p >= 90 ? " is-high" : ""}" role="meter" aria-label="${esc(w.label)} quota used" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${fill}"><span style="width:${fill}%"></span></span>`}
      <b${p === null ? ' class="uz-quiet"' : ""}>${stale ? "No recent reading" : p === null ? "No reading" : pct(p) + " used"}</b>
      ${bits ? `<small>${bits}</small>` : ""}
    </div>`;
  }
  function planCell(a) {
    const p = a.plan;
    if (isRouterPlus(a) && !p.plan_id) return "<span><b>Pay as you go</b></span>";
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
    const pass = isRouterPlus(a);
    const fallback = pass ? "Pay as you go" : p.detected ? `Auto: ${p.detected}` : "Automatic";
    const price = p.price_source === "own" && num(p.price_usd) !== null ? String(p.price_usd) : "";
    const fields = priceFields(price, p.period_months || 1);
    return `<div class="pl-edit-wrap${state.editing === a.id ? " is-open" : ""}" id="pl-edit-${a.id}"${state.editing === a.id ? "" : ' aria-hidden="true" inert'}><div class="pl-edit-inner"><form class="pl-edit" data-pl-form="${a.id}">
      <label>Plan<select name="plan_id"><option value="">${esc(fallback)}</option>${plans
        .map((c) => `<option value="${c.id}"${c.id === picked ? " selected" : ""}>${esc(c.label)}, ${perMonth(c.monthly_usd)}${c.published_monthly_usd ? ` (${priceShort(c.published_monthly_usd)})` : ""}</option>`)
        .join("")}</select></label>
      ${pass ? `<p class="pl-hint">Amounts in parentheses are monthly allowances. Selecting a Pass won’t change your subscription or past usage.</p>
        <details class="pl-fold"${price ? " open" : ""}><summary>Price paid for Pass</summary>${fields}</details>` : `${fields}
        <label>Plan changed on<input type="date" name="changed_on" max="${new Date().toISOString().slice(0, 10)}"></label>
        <p class="pl-hint">A date starts a new period, also when a promotion ends on the same plan. Without one, this corrects the current period.</p>
        <label class="check"><input type="checkbox" name="fuse_only"${a.fuse_only ? " checked" : ""}>Used only through Fuse</label>`}
      <p class="pl-msg" role="alert" data-pl-msg></p>
      <div class="pl-actions"><button type="submit" class="btn sm">Save plan</button><button type="button" class="btn ghost sm" data-pl-cancel="${a.id}">Cancel</button></div>
    </form></div></div>`;
  }
  function accountRow(a) {
    const m = a.month;
    const open = state.account === a.id;
    const util = num(m.utilization);
    const owner = admin && !a.own && a.owner && a.owner !== a.name ? `<span>Owner: ${esc(a.owner)}</span>` : "";
    const pass = isRouterPlus(a);
    const meta = pass ? (admin && !a.own && !a.owner ? "Site key" : "") : a.read_at ? "Updated " + ago(a.read_at) : "No readings yet";
    const noMeter = pass ? (a.plan.plan_id ? passAllowance(a.plan) : "Paid requests appear in Usage.")
      : ["mimo", "devin"].includes(a.provider) ? "No quota meter reported" : "No quota reading yet";
    const mixed = a.provider === "lyber" || m.reasons.includes("mixed");
    const notes = [
      m.current_usd != null && m.current_usd !== m.realized_usd ? `${money(m.current_usd)} included in the current period` : "",
      m.available_usd != null ? `Est. ${m.limited || m.confidence !== "high" ? "≈" : ""}${perMonth(m.available_usd)} available${m.bonus_usd > 0 || m.offer_usd > 0 ? " with bonuses" : ""}` : "",
      m.current_usd != null && m.realized_per_dollar != null && !a.disabled
        ? `${ratioText(m.realized_per_dollar)} API value per ${a.plan.price_source === "own" ? "paid" : "list"} dollar at this pace` : "",
      m.bonus_resets && m.bonus_usd > 0 ? `${plural(m.bonus_resets, "early reset")} gave back about ${money(m.bonus_usd)}` : "",
      num(m.offer_usd) >= 0.01 ? `Offers covered about ${money(m.offer_usd)}` : "",
      num(a.unmetered_share) > 0 ? `${share(a.unmetered_share)} of requests without token counts` : "",
      num(a.offsite_share) > 0 ? `${share(a.offsite_share)} of quota used without a matching request` : "",
    ];
    const warnings = [
      mixed ? "Paid and included usage may overlap, so value and utilization are uncertain." : "",
      m.possible_usd != null && (m.limited || m.confidence === "low") && !mixed ? estimateStatus(m) : "",
      m.unpriced ? `Partial API value: ${plural(m.unpriced, "usage record")} without a price.` : "",
    ].filter(Boolean);
    const actions = editable(a) ? `<div class="pl-acct-actions">
        <button type="button" class="btn ghost sm" data-pl-open="${a.id}" aria-expanded="${open}" aria-controls="pl-detail">${open ? "Hide details" : "Details"}</button>
        <button type="button" class="btn ghost sm" data-pl-edit="${a.id}" aria-expanded="${state.editing === a.id}" aria-controls="pl-edit-${a.id}">${a.plan.label || a.plan.detected ? "Edit plan" : "Pick a plan"}</button>
      </div>` : "";
    return `<li class="pl-acct${open ? " is-open" : ""}">
      <div class="pl-acct-top">
        <div class="pl-acct-id">
          <div class="pl-acct-name"><h3 id="pl-acct-${a.id}">${esc(a.name)}</h3>${a.disabled ? '<span class="uz-badge">Disabled</span>' : ""}</div>
          <p class="pl-acct-meta">${planCell(a)}${owner}${facts([meta])}</p>
        </div>
        <div class="pl-acct-stat"><span>${pass ? `Pass use (${data.days}d)` : "Included"}</span><b class="pl-val-num">${m.realized_usd == null ? "Unknown" : money(m.realized_usd)}</b></div>
        ${pass ? "" : `<div class="pl-acct-stat"><span>Est. utilization</span><b class="pl-val-num">${util === null ? "—" : share(util)}</b></div>`}
      </div>
      <div class="pl-acct-body">
        <div class="pl-acct-quota">${a.windows.length ? [...a.windows].sort((x, y) => quotaGroup(x).localeCompare(quotaGroup(y)) || (num(x.span) || 0) - (num(y.span) || 0)).map(quotaLine).join("") : `<p class="uz-quiet">${esc(noMeter)}</p>`}</div>
        ${actions}
      </div>
      ${notes.some(Boolean) ? `<p class="pl-note facts">${facts(notes)}</p>` : ""}
      ${warnings.map((text) => `<p class="pl-note warn">${esc(text)}</p>`).join("")}
      ${editable(a) ? editForm(a) : ""}
    </li>`;
  }
  function renderAccounts() {
    renderSummary();
    const el = $("[data-pl-accounts]");
    const box = $("[data-pl-detail]");
    if (el.contains(box)) el.after(box);
    if (!data.accounts.length) {
      el.innerHTML = '<p class="uz-panel uz-empty">No accounts yet. One appears once Fuse reads a subscription’s quota.</p>';
      return;
    }
    if (state.editing && !accountById(state.editing)) state.editing = 0;
    const providers = [...new Set(data.accounts.map((a) => a.provider))];
    el.innerHTML = providers.map((p) => {
      const rows = data.accounts.filter((a) => a.provider === p);
      const costs = rows.filter((a) => !a.disabled && num(a.month.cost_usd));
      return `<section class="uz-panel pl-group-card" aria-labelledby="pl-prov-${esc(p)}">
        <header class="pl-group-head">
          <div class="pl-group-title">
            <i class="uz-dot" style="background:${providerColor(p)}"></i>
            <h2 id="pl-prov-${esc(p)}">${esc(rows[0].provider_label)}</h2>
          </div>
          ${costs.length > 1 ? `<span class="uz-sub">${perMonth(costs.reduce((s, a) => s + num(a.month.cost_usd), 0))} total</span>` : ""}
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
      fuse_only: field("fuse_only")?.checked,
      changed_on: field("changed_on")?.value || null,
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
        <h2 id="pl-detail-title" tabindex="-1">Details<span class="visually-hidden"> for ${esc(a.name)}</span></h2>
        <form class="pl-dates" data-pl-dates>
          <label>From (UTC)<input type="date" name="start" value="${esc(state.start)}" required></label>
          <label>To (UTC)<input type="date" name="end" value="${esc(state.end)}" required></label>
          <button type="submit" class="btn ghost sm">Show</button>
          <button type="button" class="btn ghost sm" data-pl-close>Close</button>
        </form>
      </header>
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
      if (!r.ok) throw new Error(r.status === 404 ? "This account is not available." : await errorText(r, "Could not load this account. Try again shortly."));
      const fresh = await r.json();
      if (own !== detailController) return;
      detail = fresh;
      renderDetail();
    } catch (err) {
      if (err.name === "AbortError") return;
      body.innerHTML = `<p class="uz-empty">${esc(err instanceof TypeError ? "Could not load this account. Try again shortly." : err.message)}</p>`;
    } finally {
      if (own === detailController) body.removeAttribute("aria-busy");
    }
  }
  function renderDetail() {
    const box = $("[data-pl-detail]");
    const dates = box.querySelector("[data-pl-dates]");
    dates.elements.namedItem("start").value = detail.start.slice(0, 10);
    dates.elements.namedItem("end").value = lastDay(detail.end);
    const usage = isRouterPlus(detail) ? usageBlock() : quotaBlock() + usageBlock() + cyclesBlock();
    box.querySelector("[data-pl-detail-body]").innerHTML = usage + compareBlock(editable(accountById(detail.id)));
    drawQuota();
    drawDaily();
  }

  /* Quota % per window (stepped lines) over Fuse cost per hour (bars). */
  function usageLabel() {
    return isRouterPlus(detail) ? "Pass" : detail.provider === "lyber" ? "Recorded" : "Included";
  }
  function quotaBlock() {
    const legend =
      (detail.windows || []).map((w, i) => `<span><i class="uz-dot" style="background:${cssVar(WINDOW_COLORS[i % WINDOW_COLORS.length])}"></i>${esc(w.label)} used</span>`).join("") +
      `<span><i class="uz-dot" style="background:${cssVar("--uz-s4")}"></i>${usageLabel()} API value per hour</span>`;
    return `<section class="pl-block" aria-labelledby="pl-quota-title">
      <div><h3 id="pl-quota-title">Quota and ${usageLabel().toLowerCase()} API value</h3><p class="uz-sub">Lines break at resets and long pauses.</p></div>
      <div class="pl-plot" data-pl-quota></div>
      <div class="uz-legend">${legend}</div>
      <p class="pl-readout facts" data-pl-readout></p>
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
      parts.unshift(`${when(t, SHORT)} UTC`);
      out.innerHTML = facts(parts);
      node.setAttribute("aria-valuenow", Math.floor(t));
      node.setAttribute("aria-valuetext", parts.join(", "));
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
          <td data-label="Started (UTC)">${esc(when(c.start, SHORT))}</td>
          <td data-label="Last reading (UTC)">${esc(when(c.end, SHORT))}</td>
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
      <thead><tr><th scope="col">Window</th><th scope="col">Started (UTC)</th><th scope="col">Last reading (UTC)</th><th scope="col" class="num">Used</th><th scope="col" class="num">API value</th><th scope="col" class="num">Full window</th><th scope="col" class="num">Requests</th><th scope="col">Notes</th></tr></thead>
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
    return `<p class="uz-sub">Plans: ${esc(names.join(", then "))}. Estimates count the current plan only.</p>`;
  }
  function cyclesBlock() {
    return `<section class="pl-block" aria-labelledby="pl-cycles-title">
      <div><h3 id="pl-cycles-title">Quota cycles</h3><p class="uz-sub">Whole cycles that touch these dates. Windows overlap, so the rows do not add up to the range.</p>${planHistory()}</div>
      ${detail.cycles.length ? `<details class="pl-fold"><summary>${plural(detail.cycles.length, "cycle")}</summary><div data-pl-cycles>${cyclesTable()}</div></details>` : cyclesTable()}
    </section>`;
  }

  /* Fuse usage breakdown. */
  function usageBlock() {
    const u = detail.usage || {};
    const t = u.totals || {};
    const models = u.models || [];
    if (isRouterPlus(detail) && !models.length) return '<p class="uz-empty">No Pass usage recorded in this range.</p>';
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
      <div><h3 id="pl-usage-title">${usageLabel()} usage</h3>${detail.provider === "lyber" ? '<p class="uz-sub">The included share is unknown.</p>' : ""}
        ${isRouterPlus(detail) ? '<p class="uz-sub">Included requests recorded by Fuse, not a live balance. Paid requests are excluded.</p>' : ""}</div>
      <div class="uz-stats pl-usage-stats">
        ${stat("API value", money(t.cost_usd), [t.unpriced ? `${plural(t.unpriced, "request")} unpriced` : ""])}
        ${stat("Requests", intFmt.format(t.requests || 0), [t.requests ? `${intFmt.format(t.ok || 0)} succeeded` : ""])}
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
      <h4>By model</h4>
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
        const tip = `${dayLabel(day)}: ${money(d.cost_usd)}, ${compact(d.tokens)} tokens, ${plural(d.requests || 0, "request")}`;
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
    return `<td class="num" data-label="${esc(label)}" title="Provider ${exact(d.reported)}, Fuse ${exact(d.fuse)}">${num(d.reported) === null ? '<span class="uz-quiet">—</span>' : figure(key, d.reported)}<small>Fuse ${figure(key, d.fuse)}${p === null ? "" : " " + deltaText(p)}</small></td>`;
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
      <h4 id="pl-days-title">Daily check</h4>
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
        <span class="uz-sub">${r.source === "api" ? "Fetched" : "Added manually"} ${esc(when(r.created_at, { month: "short", day: "numeric" }))}</span>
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
      <summary id="pl-report-title">Add provider figures manually</summary>
      <form class="pl-report-form" data-pl-report aria-labelledby="pl-report-title">
        <p class="pl-hint">Leave out what the provider does not show. Input excludes cache reads and writes, Prompt includes both, Tokens is the total.</p>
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
    const body = reports.length ? (days.length ? dailyCheck(days) : "") + others.map((r) => reportHtml(r, canEdit)).join("")
      : isRouterPlus(detail) ? "" : '<p class="uz-empty">No provider figures for these dates.</p>';
    return `<section class="pl-block" aria-labelledby="pl-compare-title">
      <div class="pl-block-head">
        <div><h3 id="pl-compare-title">Compare with provider</h3>${reports.length ? '<p class="uz-sub">Reports keep their full dates and may include paid usage. A difference does not prove use outside Fuse.</p>' : ""}</div>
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
    btn.textContent = "Fetching…";
    try {
      await post(`/plans/account/${id}/reports/fetch`, { start, end }, "Could not fetch the provider’s figures. Try again.");
      if (state.account !== id) return;
      state.fetched = `Fetched provider figures for ${dayLabel(start)} to ${dayLabel(end)}.`;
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
    resetHistory();
    data = null;
    $("[data-pl-changes]").hidden = true;
    const msg = '<p class="uz-panel uz-empty">Could not load plans. <button type="button" class="btn sm" data-pl-reload>Try again</button></p>';
    $("[data-plans-status]").textContent = "Could not load plans";
    $("[data-pl-keys]").innerHTML = "";
    $("[data-pl-how]").hidden = true;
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
    resetHistory();
    if (state.tab === "history") historyRequest = fetchHistory();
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
        resetHistory();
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
      if (state.tab === "compare") renderCompare();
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
        resetHistory();
        syncTabs();
        syncUrl();
        showHistory();
        return;
      }
      state.days = days;
      state.allHistory = false;
      state.start = state.end = "";
      state.allCycles = false;
      if (state.account && state.tab === "accounts") loadDetail();
      load();
    } else if (ds.plGroup) {
      if (ds.plGroup === state.group || !data) return;
      state.group = ds.plGroup;
      syncPressed("[data-pl-groups]", "data-pl-group", state.group);
      syncUrl();
      renderCompare();
      renderHistory();
    } else if (ds.plUnit) {
      if (ds.plUnit === state.unit || !data) return;
      state.unit = ds.plUnit;
      syncPressed("[data-pl-units]", "data-pl-unit", state.unit);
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
