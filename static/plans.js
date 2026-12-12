/* Plans page: fetches /plans.json and lays out what each subscription plan
   gives at API prices: two to four plans side by side (from a preset or the
   list), every measured plan in one list grouped by provider or by price,
   and the viewer's accounts (their owner edits the plan there) with, for the
   account opened, its quota history, Fuse usage and the provider's own
   figures beside Fuse's (/plans/account/<id>). Built on the Usage page's .uz
   pieces. Relies on escapeText() and csrfToken() from app.js. */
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
  // Window lengths plans compare on, shortest first.
  const VIEW_ORDER = ["5h", "1d", "7d", "30d", "plan"];
  // Windows too short to set a plan's month (app/plan_usage/views.py _possible).
  const SHORT_WINDOWS = ["5h", "1d"];
  // Price points plans are grouped by: each plan goes to the nearest on a log scale.
  const PRICE_POINTS = [5, 10, 20, 50, 100, 200, 500];
  const COMPARE_MAX = 4;
  const TOKEN_KEYS = ["input", "cache_read", "cache_write", "output"];
  const ROUGH = "Rough: measured from little data so far";
  const METRICS = [["requests", "Requests"], ["input", "Input"], ["prompt", "Prompt"], ["cache_read", "Cache read"], ["cache_write", "Cache write"], ["output", "Output"], ["tokens", "Tokens"], ["cost_usd", "Cost"]];
  const USAGE_COLUMNS = ["Requests", "Input", "Cache read", "Cache write", "Output", "Cost"];
  const PERIODS = [[1, "Monthly"], [3, "Every 3 months"], [6, "Every 6 months"], [12, "Yearly"]];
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
    unit: params.get("unit") === "tokens" ? "tokens" : "usd",
    group: params.get("group") === "price" ? "price" : "provider",
    compare: [...new Set((params.get("compare") || "").split(",").map(Number).filter((n) => Number.isInteger(n) && n > 0))].slice(0, COMPARE_MAX),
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
  // A whole price drops its cents: "$100/mo", "$19.99/mo".
  function perMonth(v) {
    const n = num(v);
    if (n === null) return "—";
    return (Number.isInteger(Math.round(n * 100) / 100) ? (n < 0 ? "-$" : "$") + intFmt.format(Math.abs(n)) : money(n)) + "/mo";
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
        <div class="uz-seg" role="group" aria-label="Show plan figures in" data-pl-units>
          <button type="button" data-pl-unit="usd" aria-pressed="false" title="What the use would cost at API prices">API $</button>
          <button type="button" data-pl-unit="tokens" aria-pressed="false" title="Input, cache and output tokens together">Tokens</button>
        </div>
        <div class="uz-seg uz-range pl-range" role="group" aria-label="Measure plans over" data-pl-range>
          ${RANGES.map((d) => `<button type="button" data-days="${d}" aria-pressed="false" title="Quota cycles of the last ${d} days">${d}d</button>`).join("")}
        </div>
      </div>
    </header>
    <section class="uz-panel pl-side" aria-labelledby="pl-side-title">
      <header class="uz-panel-head"><div><h2 id="pl-side-title">Side by side</h2><p class="uz-sub">What each plan gives you at API prices, measured from Fuse's own traffic</p></div></header>
      <div class="pl-side-body" data-pl-side></div>
    </section>
    <section class="uz-panel" aria-labelledby="pl-all-title">
      <header class="uz-panel-head">
        <div><h2 id="pl-all-title">Every plan</h2><p class="uz-sub" data-pl-all-sub></p></div>
        <div class="uz-panel-tools">
          <div class="uz-seg uz-seg-sm" role="group" aria-label="Group plans" data-pl-groups>
            <button type="button" data-pl-group="provider" aria-pressed="false">By provider</button>
            <button type="button" data-pl-group="price" aria-pressed="false">By price</button>
          </div>
        </div>
      </header>
      <div data-pl-table></div>
    </section>
    <section class="uz-panel pl-accounts" aria-labelledby="pl-accounts-title">
      <header class="uz-panel-head"><div><h2 id="pl-accounts-title">Your accounts</h2><p class="uz-sub">Quota now, and what each account gave over the chosen range</p></div></header>
      <p class="pl-sum" data-pl-sum></p>
      <div data-pl-accounts></div>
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
    state.unit === "usd" ? q.delete("unit") : q.set("unit", state.unit);
    state.group === "provider" ? q.delete("group") : q.set("group", state.group);
    state.compare.length ? q.set("compare", state.compare.join(",")) : q.delete("compare");
    state.account ? q.set("account", state.account) : q.delete("account");
    state.account && state.start ? q.set("start", state.start) : q.delete("start");
    state.account && state.end ? q.set("end", state.end) : q.delete("end");
    history.replaceState(null, "", location.pathname + (q.toString() ? "?" + q : "") + location.hash);
  }
  function stat(label, value, sub) {
    return `<div class="uz-stat"><p class="uz-stat-top"><span>${esc(label)}</span></p><p class="uz-stat-value">${value}</p><p class="uz-stat-sub">${esc(sub)}</p></div>`;
  }
  function renderCaption() {
    $("[data-plans-status]").innerHTML = `<b>Measured over the last ${data.days} days</b> · ${plural(measuredTiers().length, "plan")} · ${plural(data.accounts.length, "account")}`;
  }

  /* —— Plans: what each tier gives —— */
  // Whole dollars from $100 up: a month reads "$539", a window "$31.00".
  function dollars(v) {
    const n = num(v);
    return n !== null && Math.abs(n) >= 100 ? (n < 0 ? "-$" : "$") + intFmt.format(Math.round(Math.abs(n))) : money(v);
  }
  function tokenTotal(t) {
    return t ? TOKEN_KEYS.reduce((s, k) => s + (num(t[k]) || 0), 0) : null;
  }
  function ratioText(r) {
    return `${Number(r.toFixed(r >= 10 ? 0 : 1))}×`;
  }
  function measuredTiers() {
    return (data.tiers || []).filter((t) => Object.keys(t.by_window || {}).length);
  }
  function tierById(id) {
    return (data.tiers || []).find((t) => t.plan_id === id) || null;
  }
  function planName(t) {
    return `${t.provider_label} ${t.label}`;
  }
  function pricePoint(usd) {
    const n = num(usd);
    if (!n || n <= 0) return null;
    const off = (p) => Math.abs(Math.log(p / n));
    return PRICE_POINTS.reduce((best, p) => (off(p) < off(best) ? p : best));
  }
  // Cheapest first; at one price, the larger month first.
  function byPrice(a, b) {
    return (num(a.monthly_usd) ?? Infinity) - (num(b.monthly_usd) ?? Infinity) || (num(b.possible_usd) || 0) - (num(a.possible_usd) || 0);
  }
  function windowKeys(tiers) {
    const keys = [...new Set(tiers.flatMap((t) => Object.keys(t.by_window || {})))];
    const at = (k) => (VIEW_ORDER.includes(k) ? VIEW_ORDER.indexOf(k) : VIEW_ORDER.length);
    return keys.sort((a, b) => at(a) - at(b) || a.localeCompare(b));
  }
  function windowLabel(k) {
    const t = (data.tiers || []).find((x) => (x.by_window || {})[k]);
    return t ? t.by_window[k].label : k;
  }
  // A plan's figure in the chosen unit: "month" at full use, "per1" that
  // month per $1 of price, or a window key for 100% of that window.
  function measure(t, what) {
    const tokens = state.unit === "tokens";
    if (what === "month") return tokens ? tokenTotal(t.possible_tokens) : num(t.possible_usd);
    if (what === "per1") {
      const m = measure(t, "month");
      return m !== null && num(t.monthly_usd) ? m / t.monthly_usd : null;
    }
    const w = (t.by_window || {})[what];
    return w ? (tokens ? tokenTotal(w.tokens) : num(w.usd)) : null;
  }
  function measureText(v, what, short = false) {
    if (v === null) return "—";
    if (state.unit === "tokens") return compact(v) + (short ? "" : " tokens");
    return what === "per1" ? ratioText(v) : dollars(v);
  }
  // The other unit, under the figure: tokens under dollars and the reverse.
  function altText(t, what) {
    if (what === "per1") return state.unit === "tokens" ? "per $1 of price" : "API value per $1";
    const w = what === "month" ? { usd: t.possible_usd, tokens: t.possible_tokens } : (t.by_window || {})[what] || {};
    if (state.unit === "tokens") return num(w.usd) === null ? "" : `${dollars(w.usd)} at API prices`;
    const total = tokenTotal(w.tokens);
    return total ? `${compact(total)} tokens` : "";
  }
  // A month rests on the long windows; a window on itself.
  function rough(t, what) {
    const wins = t.by_window || {};
    const keys = what === "month" || what === "per1" ? Object.keys(wins).filter((k) => !SHORT_WINDOWS.includes(k)) : [what];
    return keys.some((k) => wins[k] && wins[k].confidence !== "high");
  }
  // A bar on a shared scale. On a dollar scale a month's tick marks the plan's price.
  function barHtml(t, v, top, what) {
    const w = v === null || !top ? 0 : Math.max(0.75, Math.min(100, (v / top) * 100));
    const price = what === "month" && state.unit === "usd" ? num(t.monthly_usd) : null;
    const tick = price !== null && top ? `<i class="pl-tick" style="left:${Math.min(100, (price / top) * 100).toFixed(2)}%"></i>` : "";
    return `<span class="pl-track" aria-hidden="true"><span class="pl-fill" style="width:${w.toFixed(2)}%;background:${providerColor(t.provider)}"></span>${tick}</span>`;
  }
  function scaleTop(tiers, what) {
    const values = tiers.map((t) => measure(t, what) || 0);
    const prices = what === "month" && state.unit === "usd" ? tiers.map((t) => num(t.monthly_usd) || 0) : [];
    return Math.max(0, ...values, ...prices);
  }
  function priceText(t) {
    return num(t.monthly_usd) === null ? "No price" : perMonth(t.monthly_usd) + (t.confirmed ? "" : "*");
  }

  /* —— Side by side —— */
  // One preset per provider with two measured tiers, and one per price point
  // two providers share.
  function presets() {
    const tiers = measuredTiers();
    const out = [];
    const count = (p) => tiers.filter((t) => t.provider === p).length;
    [...new Set(tiers.map((t) => t.provider))].sort((a, b) => count(b) - count(a)).forEach((p) => {
      const mine = tiers.filter((t) => t.provider === p).sort(byPrice);
      if (mine.length >= 2) out.push({ label: `${mine[0].provider_label} tiers`, ids: mine.slice(0, COMPARE_MAX).map((t) => t.plan_id) });
    });
    [...new Set(tiers.map((t) => pricePoint(t.monthly_usd)).filter(Boolean))].sort((a, b) => a - b).forEach((point) => {
      const near = tiers.filter((t) => pricePoint(t.monthly_usd) === point).sort((a, b) => (num(b.possible_usd) || 0) - (num(a.possible_usd) || 0));
      if (new Set(near.map((t) => t.provider)).size >= 2) out.push({ label: `Around $${point}/mo`, ids: near.slice(0, COMPARE_MAX).map((t) => t.plan_id) });
    });
    return out;
  }
  // The plans side by side, cheapest first: the ones picked, else the first preset.
  function chosen() {
    const tiers = measuredTiers();
    let ids = state.compare.filter((id) => tiers.some((t) => t.plan_id === id));
    if (!ids.length) {
      const first = presets()[0];
      ids = first ? first.ids : [...tiers].sort((a, b) => (num(b.possible_usd) || 0) - (num(a.possible_usd) || 0)).slice(0, 2).map((t) => t.plan_id);
    }
    return ids.map(tierById).sort(byPrice);
  }
  function sameSet(a, b) {
    return a.length === b.length && a.every((x) => b.includes(x));
  }
  function verdict(base, t) {
    const name = `<strong>${esc(planName(t))}</strong>`;
    const what = state.unit === "tokens" ? "tokens" : "API value";
    const pr = num(t.monthly_usd) && num(base.monthly_usd) ? t.monthly_usd / base.monthly_usd : null;
    const a = measure(base, "month");
    const b = measure(t, "month");
    const vr = a && b !== null ? b / a : null;
    let cost = "has no known price";
    if (pr !== null && Math.abs(pr - 1) < 0.05) cost = `costs the same as ${esc(planName(base))}`;
    else if (pr !== null && pr > 1) cost = `costs <b>${ratioText(pr)}</b> as much as ${esc(planName(base))}`;
    else if (pr !== null) cost = `costs <b>${Math.round((1 - pr) * 100)}% less</b> than ${esc(planName(base))}`;
    let gives = "is not measured over a month yet";
    if (vr !== null && vr >= 1.05) gives = `gives <b>${ratioText(vr)}</b> the ${what} a month`;
    else if (vr !== null && vr <= 0.95) gives = `gives <b>${Math.round((1 - vr) * 100)}% less</b> ${what} a month`;
    else if (vr !== null) gives = `gives about the same ${what} a month`;
    return `${name} ${cost} and ${gives}.`;
  }
  function single(t) {
    const m = measure(t, "month");
    if (m === null) return `<strong>${esc(planName(t))}</strong> is not measured over a month yet. Its windows are below.`;
    const back = num(t.value_per_dollar);
    return `<strong>${esc(planName(t))}</strong> gives <b>${measureText(m, "month")}</b> a month at full use${back !== null && num(t.monthly_usd) ? ` for ${perMonth(t.monthly_usd)}: <b>${ratioText(back)}</b> what it costs` : ""}.`;
  }
  function metricGroup(plans, what, title, sub) {
    const values = plans.map((t) => measure(t, what));
    const top = scaleTop(plans, what);
    const mixed = new Set(plans.map((t) => t.provider)).size > 1;
    const base = values[0];
    const rows = plans
      .map((t, i) => {
        const v = values[i];
        const isRough = v !== null && rough(t, what);
        const x = i && v !== null && base ? `<span class="pl-x" title="${esc(`Compared with ${planName(plans[0])}`)}">${ratioText(v / base)}</span>` : "";
        return `<li class="pl-row${isRough ? " is-rough" : ""}">
          <span class="pl-row-name"><i class="uz-dot" style="background:${providerColor(t.provider)}"></i><span>${esc(mixed ? planName(t) : t.label)}</span></span>
          ${barHtml(t, v, top, what)}
          <span class="pl-row-val"${isRough ? ` title="${ROUGH}"` : ""}><b>${isRough ? "≈" : ""}${v === null ? "Not measured" : measureText(v, what)}</b>${v === null ? "" : `<small>${esc(altText(t, what))}</small>`}</span>
          <span class="pl-row-x">${x}</span>
        </li>`;
      })
      .join("");
    // What the provider says one tier gives against another, beside what was measured.
    const said = what === "month" || what === "per1" ? [] : plans.slice(1)
      .filter((t) => t.provider === plans[0].provider && num(t.published?.[what]) && num(plans[0].published?.[what]))
      .map((t) => `${esc(t.provider_label)} says ${esc(t.label)} is ${ratioText(t.published[what] / plans[0].published[what])} ${esc(plans[0].label)}`);
    return `<section class="pl-metric" aria-labelledby="pl-m-${esc(what)}">
      <h3 id="pl-m-${esc(what)}">${esc(title)}</h3>
      <p class="uz-sub">${esc(sub)}</p>
      <ol class="pl-rows">${rows}</ol>
      ${said.length ? `<p class="pl-said">${said.join("; ")}</p>` : ""}
    </section>`;
  }
  function renderSide() {
    const el = $("[data-pl-side]");
    const tiers = measuredTiers();
    if (!tiers.length) {
      el.innerHTML = '<p class="uz-empty">No plan is measured yet. A plan is measured once one of its windows moves with Fuse traffic; a weekly figure needs about a week.</p>';
      return;
    }
    const plans = chosen();
    const ids = plans.map((t) => t.plan_id);
    const tokens = state.unit === "tokens";
    const presetHtml = presets()
      .map((p) => {
        const on = sameSet(p.ids, ids);
        return `<button type="button" class="pl-preset${on ? " on" : ""}" data-pl-preset="${p.ids.join(",")}" aria-pressed="${on}">${esc(p.label)}</button>`;
      })
      .join("");
    const others = tiers.filter((t) => !ids.includes(t.plan_id)).sort((a, b) => a.provider_label.localeCompare(b.provider_label) || byPrice(a, b));
    const groups = [...new Set(others.map((t) => t.provider_label))];
    const add = plans.length < COMPARE_MAX && others.length
      ? `<li><label class="pl-add"><span class="visually-hidden">Add a plan</span><select data-pl-add><option value="">Add a plan…</option>${groups
          .map((g) => `<optgroup label="${esc(g)}">${others.filter((t) => t.provider_label === g).map((t) => `<option value="${t.plan_id}">${esc(planName(t))} · ${priceText(t)}</option>`).join("")}</optgroup>`)
          .join("")}</select></label></li>`
      : "";
    const chips = plans
      .map((t) => `<li class="pl-chip"><i class="uz-dot" style="background:${providerColor(t.provider)}"></i><span><b>${esc(planName(t))}</b> ${priceText(t)}</span>${
        plans.length > 1 ? `<button type="button" class="pl-chip-x" data-pl-drop="${t.plan_id}" aria-label="Take ${esc(planName(t))} out"><svg viewBox="0 0 12 12" aria-hidden="true"><path d="M3 3l6 6M9 3l-6 6" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"/></svg></button>` : ""
      }</li>`)
      .join("");
    const verdicts = plans.length > 1 ? plans.slice(1).map((t, i) => `<p>${verdict(plans[i], t)}</p>`).join("") : `<p>${single(plans[0])}</p>`;
    const keys = windowKeys(plans);
    const metrics = [
      ["month", "A month at full use", tokens ? "Tokens if you use every window to the limit" : "API value if you use every window to the limit"],
      ["per1", "For each $1 it costs", tokens ? "Tokens a month per $1 of price" : "Over 1× the plan pays for itself"],
      ...keys.map((k) => {
        const label = windowLabel(k);
        const rolling = plans.some((t) => t.by_window?.[k]?.rolling);
        return [k, `${label} window`, `What one full ${label.toLowerCase()} window holds${rolling ? " (rolling)" : ""}`];
      }),
    ];
    const notes = [];
    if (plans.length > 1) notes.push(`<span>× compares each plan with ${esc(planName(plans[0]))}.</span>`);
    if (!tokens) notes.push('<span class="pl-key"><i class="pl-key-tick"></i>Price</span>');
    if (plans.some((t) => metrics.some(([what]) => measure(t, what) !== null && rough(t, what)))) notes.push(`<span class="pl-key"><i class="pl-key-rough"></i>≈ ${ROUGH.toLowerCase()}</span>`);
    if (plans.some((t) => keys.some((k) => t.by_window?.[k]?.rolling))) notes.push("<span>Rolling: use comes back one window after it was spent.</span>");
    if (plans.some((t) => !t.confirmed)) notes.push("<span>* List price not checked by an admin yet.</span>");
    notes.push("<span>Figures follow the models Fuse sent through each plan.</span>");
    el.innerHTML = `
      <div class="pl-verdict" aria-live="polite">${verdicts}</div>
      ${presetHtml ? `<div class="pl-presets" role="group" aria-label="Quick comparisons">${presetHtml}</div>` : ""}
      <ul class="pl-chips" aria-label="Plans side by side">${chips}${add}</ul>
      <div class="pl-metrics">${metrics.map(([what, title, sub]) => metricGroup(plans, what, title, sub)).join("")}</div>
      <p class="pl-legend">${notes.join("")}</p>`;
  }
  function setCompare(ids, focus) {
    state.compare = [...new Set(ids)].slice(0, COMPARE_MAX);
    syncUrl();
    renderSide();
    renderTable();
    if (focus) $(focus)?.focus({ preventScroll: true });
  }

  /* —— Every plan —— */
  // Plans an account of the viewer is on that no cycle has measured yet.
  function waitingPlans() {
    const measured = new Set(measuredTiers().map((t) => t.plan_id));
    const out = [];
    data.accounts.forEach((a) => {
      const id = a.plan.plan_id;
      if (!id || measured.has(id) || out.some((t) => t.plan_id === id)) return;
      const c = (data.catalog || []).find((x) => x.id === id);
      out.push({ plan_id: id, provider: a.provider, provider_label: a.provider_label, label: c ? c.label : a.plan.label, monthly_usd: c ? c.monthly_usd : null, confirmed: c ? c.confirmed : true, waiting: true });
    });
    return out;
  }
  function tableRow(t, keys, top, picked) {
    const name = `<span class="pl-plan-name"><i class="uz-dot" style="background:${providerColor(t.provider)}"></i>${esc(state.group === "provider" ? t.label : planName(t))}</span>`;
    const price = `<td class="num pl-col-price" data-label="Price">${num(t.monthly_usd) === null ? '<span class="uz-quiet">—</span>' : perMonth(t.monthly_usd).replace("/mo", "") + (t.confirmed ? "" : "*")}</td>`;
    if (t.waiting) {
      return `<tr class="pl-plan is-waiting"><th scope="row">${name}</th>${price}<td class="pl-col-wait" colspan="${keys.length + 3}">Measuring: a weekly figure needs about a week of use through Fuse</td></tr>`;
    }
    const cell = (what, label) => {
      const v = measure(t, what);
      const r = v !== null && rough(t, what);
      return `<td class="num" data-label="${esc(label)}"${r ? ` title="${ROUGH}"` : ""}>${v === null ? '<span class="uz-quiet">—</span>' : (r ? "≈" : "") + measureText(v, what, true)}</td>`;
    };
    const m = measure(t, "month");
    const mRough = m !== null && rough(t, "month");
    const on = picked.includes(t.plan_id);
    const full = !on && picked.length >= COMPARE_MAX;
    return `<tr class="pl-plan${on ? " is-picked" : ""}">
      <th scope="row">${name}</th>
      ${price}
      <td class="pl-col-month" data-label="A month at full use"${mRough ? ` title="${ROUGH}"` : ""}><span class="pl-month-cell${mRough ? " is-rough" : ""}">${barHtml(t, m, top, "month")}<b>${m === null ? '<span class="uz-quiet">—</span>' : (mRough ? "≈" : "") + measureText(m, "month", true)}</b></span></td>
      ${cell("per1", "Per $1")}
      ${keys.map((k) => cell(k, windowLabel(k))).join("")}
      <td class="pl-col-pick"><button type="button" class="pl-pick-btn" data-pl-pick="${t.plan_id}" aria-pressed="${on}"${full ? ` disabled title="Side by side holds up to ${COMPARE_MAX} plans"` : ""}>${on ? '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M2.5 6.5l2.25 2.25L9.5 3.75" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg>Comparing' : "Compare"}<span class="visually-hidden"> ${esc(planName(t))}</span></button></td>
    </tr>`;
  }
  function renderTable() {
    syncPressed("[data-pl-groups]", "data-pl-group", state.group);
    const el = $("[data-pl-table]");
    const tiers = measuredTiers();
    const rows = [...tiers, ...waitingPlans()];
    const tokens = state.unit === "tokens";
    $("[data-pl-all-sub]").textContent = state.group === "provider"
      ? `Each provider's tiers, cheapest first, in ${tokens ? "tokens" : "API dollars"}`
      : `Plans at about the same price, the most ${tokens ? "tokens" : "API value"} first`;
    if (!rows.length) {
      el.innerHTML = '<p class="uz-empty">Plans show here once Fuse reads a subscription account\'s quota.</p>';
      return;
    }
    const keys = windowKeys(tiers);
    const top = scaleTop(tiers, "month");
    const picked = tiers.length ? chosen().map((t) => t.plan_id) : [];
    let groups;
    if (state.group === "provider") {
      groups = [...new Set(rows.map((t) => t.provider))]
        .map((p) => ({ provider: p, label: rows.find((t) => t.provider === p).provider_label, rows: rows.filter((t) => t.provider === p).sort(byPrice) }))
        .sort((a, b) => a.label.localeCompare(b.label));
    } else {
      const points = [...new Set(rows.map((t) => pricePoint(t.monthly_usd)))].sort((a, b) => (a ?? Infinity) - (b ?? Infinity));
      groups = points.map((point) => ({
        label: point === null ? "No price" : `Around $${point}/mo`,
        rows: rows.filter((t) => pricePoint(t.monthly_usd) === point).sort((a, b) => (measure(b, "month") ?? -1) - (measure(a, "month") ?? -1)),
      }));
    }
    const cols = keys.length + 5;
    const unit = tokens ? " (tokens)" : "";
    el.innerHTML = `<div class="pl-scroll"><table class="uz-table pl-table">
      <thead><tr>
        <th scope="col">Plan</th><th scope="col" class="num">Price</th><th scope="col" class="pl-col-month">A month at full use${unit}</th><th scope="col" class="num">Per $1</th>
        ${keys.map((k) => `<th scope="col" class="num">${esc(windowLabel(k))}</th>`).join("")}
        <th scope="col" class="pl-col-pick"><span class="visually-hidden">Side by side</span></th>
      </tr></thead>
      ${groups
        .map((g) => `<tbody><tr class="pl-group"><th scope="colgroup" colspan="${cols}"><span class="pl-group-name">${g.provider ? `<i class="uz-dot" style="background:${providerColor(g.provider)}"></i>` : ""}${esc(g.label)}</span></th></tr>${g.rows.map((t) => tableRow(t, keys, top, picked)).join("")}</tbody>`)
        .join("")}
    </table></div>
    ${rows.some((t) => !t.confirmed) ? '<p class="uz-note pl-foot">* List price not checked by an admin yet. Windows show what 100% of one window holds.</p>' : '<p class="uz-note pl-foot">Windows show what 100% of one window holds.</p>'}`;
  }

  /* —— Your accounts —— */
  function renderSummary() {
    const el = $("[data-pl-sum]");
    const t = data.totals || {};
    const accounts = data.accounts;
    if (!accounts.length) {
      el.hidden = true;
      return;
    }
    el.hidden = false;
    const priced = accounts.filter((a) => a.month.cost_usd).length;
    const measured = accounts.filter((a) => num(a.month.possible_usd) !== null);
    const possible = measured.reduce((s, a) => s + a.month.possible_usd, 0);
    const util = num(t.utilization);
    const parts = [
      priced
        ? `You pay <b>${perMonth(t.cost_usd)}</b> for ${priced === accounts.length ? plural(accounts.length, "account") : `${priced} of ${plural(accounts.length, "account")}`}.`
        : "No account has a price yet.",
    ];
    if (measured.length) {
      const who = measured.length === accounts.length ? (accounts.length === 1 ? "it" : "they") : "the measured ones";
      parts.push(`Used fully, ${who} would give <b>${perMonth(possible)}</b> of API use${num(t.value_per_dollar) !== null ? `, ${ratioText(t.value_per_dollar)} what they cost` : ""}.`);
    }
    parts.push(`In the last ${data.days} days you used <b>${money(t.realized_usd)}</b>${util !== null ? `, ${share(util)} of what they allow` : " at API prices"}.`);
    el.innerHTML = parts.join(" ");
  }
  function quotaLine(w) {
    const p = num(w.pct);
    const fill = Math.max(0, Math.min(100, p || 0));
    const bits = [resetText(w.reset_at), w.rolling ? "rolling" : "", w.capacity ? `${dollars(w.capacity.usd)} when full` : ""].filter(Boolean);
    return `<div class="pl-q">
      <span class="pl-q-name">${esc(w.label)}</span>
      <span class="pl-meter${p >= 90 ? " is-high" : ""}" role="meter" aria-label="${esc(w.label)} quota used" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${fill}"><span style="width:${fill}%"></span></span>
      <b>${p === null ? "—" : pct(p)}</b>
      ${bits.length ? `<small>${bits.map((b) => `<span>${esc(b)}</span>`).join(" · ")}</small>` : ""}
    </div>`;
  }
  function planCell(a) {
    const p = a.plan;
    const name = p.label || (p.detected ? capitalize(p.detected) : "");
    let source = "no price";
    if (!p.label && p.detected) source = "detected, not in the catalog";
    else if (p.price_source === "own") source = p.period_months > 1 ? `your price, billed every ${p.period_months} months` : "your price";
    else if (p.price_source === "list") source = p.list_confirmed ? "list price" : "list price*";
    let head = `<b>${esc(name)}</b>`;
    if (!name) head = editable(a) ? `<button type="button" class="pl-pick" data-pl-edit="${a.id}">Pick a plan</button>` : "<b>No plan</b>";
    return `<div class="pl-acct-plan">${head}${num(p.monthly_usd) !== null ? `<span>${perMonth(p.monthly_usd)}</span>` : ""}<small>${esc(source)}</small></div>`;
  }
  function editForm(a) {
    const p = a.plan;
    const plans = (data.catalog || []).filter((c) => c.provider === a.provider);
    const picked = p.confirmed ? p.plan_id : null;
    const auto = p.detected ? `Automatic (detected “${p.detected}”)` : "Automatic";
    const price = p.price_source === "own" && num(p.price_usd) !== null ? String(p.price_usd) : "";
    return `<form class="pl-edit" id="pl-edit-${a.id}" data-pl-form="${a.id}"${state.editing === a.id ? "" : " hidden"}>
      <label>Plan<select name="plan_id"><option value="">${esc(auto)}</option>${plans
        .map((c) => `<option value="${c.id}"${c.id === picked ? " selected" : ""}>${esc(c.label)} · ${perMonth(c.monthly_usd)}</option>`)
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
  function accountRow(a) {
    const m = a.month;
    const open = state.account === a.id;
    const util = num(m.utilization);
    const meta = [a.provider_label, a.disabled ? "disabled" : "", a.read_at ? "read " + ago(a.read_at) : "not read yet"].filter(Boolean).join(" · ");
    const notes = [];
    if (num(a.offsite_share) > 0.05) notes.push(`<p class="pl-note warn">${share(a.offsite_share)} of quota use came from outside Fuse. That use is left out of what the plan is worth.</p>`);
    if (num(a.unmetered_share) > 0) notes.push(`<p class="pl-note">${share(a.unmetered_share)} of requests had no token counts.</p>`);
    const use = util === null
      ? `<p class="uz-sub">${num(m.possible_usd) === null ? "Full use not measured yet" : ""}</p>`
      : `<span class="pl-meter is-use" role="meter" aria-label="Share of full use" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(Math.min(1, util) * 100)}"><span style="width:${Math.min(100, util * 100).toFixed(1)}%"></span></span>
         <p class="uz-sub">${share(util)} of ${perMonth(m.possible_usd)} possible</p>`;
    return `<li class="pl-acct${open ? " is-open" : ""}">
      <div class="pl-acct-id">
        <h3 id="pl-acct-${a.id}" title="${esc(a.name)}"><i class="uz-dot" style="background:${providerColor(a.provider)}"></i><span>${esc(a.name).replace("@", "@<wbr>")}</span></h3>
        <p class="pl-acct-meta">${esc(meta)}</p>
        ${admin && !a.own && a.owner ? `<p class="pl-acct-meta">${esc(a.owner)}</p>` : ""}
        <div class="pl-acct-actions">
          ${editable(a) ? `<button type="button" class="btn ghost sm" data-pl-edit="${a.id}" aria-expanded="${state.editing === a.id}" aria-controls="pl-edit-${a.id}">Edit plan</button>
          <button type="button" class="btn ghost sm" data-pl-open="${a.id}" aria-expanded="${open}" aria-controls="pl-detail">${open ? "Hide details" : "Details"}</button>` : ""}
        </div>
      </div>
      ${planCell(a)}
      <div class="pl-acct-quota">${a.windows.length ? a.windows.map(quotaLine).join("") : '<p class="uz-quiet">No quota reading yet</p>'}</div>
      <div class="pl-acct-use"><p><b>${money(m.realized_usd)}</b> <span class="uz-sub">in ${data.days}d</span></p>${use}</div>
      ${notes.join("")}
      ${editable(a) ? editForm(a) : ""}
    </li>`;
  }
  function renderAccounts() {
    renderSummary();
    const el = $("[data-pl-accounts]");
    if (!data.accounts.length) {
      el.innerHTML = '<p class="uz-empty">Plans fill in as Fuse reads each subscription account\'s quota; weekly values need about a week of use.</p>';
      return;
    }
    if (state.editing && !accountById(state.editing)) state.editing = 0;
    const unconfirmed = data.accounts.some((a) => a.plan.price_source === "list" && !a.plan.list_confirmed);
    el.innerHTML = `<div class="pl-acct-head" aria-hidden="true"><span>Account</span><span>Plan</span><span>Quota now</span><span>Used</span></div>
      <ul class="pl-accts" aria-labelledby="pl-accounts-title">${data.accounts.map(accountRow).join("")}</ul>
      ${unconfirmed ? '<p class="uz-note pl-foot">* List price not checked by an admin yet.</p>' : ""}`;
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
    const form = root.querySelector(`[data-pl-form="${id}"]`);
    const btn = root.querySelector(`.pl-acct-actions [data-pl-edit="${id}"]`);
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
  function renderPlans() {
    syncPressed("[data-pl-units]", "data-pl-unit", state.unit);
    renderSide();
    renderTable();
  }
  function paint() {
    renderCaption();
    renderPlans();
    renderAccounts();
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
    $("[data-pl-sum]").hidden = true;
    ["[data-pl-side]", "[data-pl-table]", "[data-pl-accounts]"].forEach((s) => ($(s).innerHTML = msg));
  }
  async function load() {
    syncPressed("[data-pl-range]", "data-days", state.days);
    syncPressed("[data-pl-units]", "data-pl-unit", state.unit);
    syncPressed("[data-pl-groups]", "data-pl-group", state.group);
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
    } else if (ds.plUnit) {
      if (ds.plUnit === state.unit || !data) return;
      state.unit = ds.plUnit;
      syncUrl();
      renderPlans();
    } else if (ds.plGroup) {
      if (ds.plGroup === state.group || !data) return;
      state.group = ds.plGroup;
      syncUrl();
      renderTable();
      $(`[data-pl-group="${state.group}"]`)?.focus();
    } else if (ds.plPreset) {
      setCompare(ds.plPreset.split(",").map(Number), `[data-pl-preset="${ds.plPreset}"]`);
    } else if (ds.plPick) {
      const id = Number(ds.plPick);
      const ids = chosen().map((t) => t.plan_id);
      setCompare(ids.includes(id) ? ids.filter((x) => x !== id) : [...ids, id], `[data-pl-pick="${id}"]`);
    } else if (ds.plDrop) {
      const id = Number(ds.plDrop);
      setCompare(chosen().map((t) => t.plan_id).filter((x) => x !== id), ".pl-chip-x, [data-pl-add]");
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
  root.addEventListener("change", (e) => {
    const select = e.target;
    if (!select.matches("[data-pl-add]") || !select.value) return;
    const id = Number(select.value);
    setCompare([...chosen().map((t) => t.plan_id), id], `[data-pl-drop="${id}"]`);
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
