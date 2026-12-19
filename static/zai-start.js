// Z.ai Start Plan (/zai/start): sign in with a Z.ai account, claim the free
// GLM tokens Z.ai offers through ZCode, and see what is left of them. The
// server renders the first state into #zai-start-state; every action answers
// with JSON and the page redraws from GET /zai/start/state. The page's CSP
// allows no inline script, so all of it lives here.
(() => {
  const root = document.querySelector("[data-zai-start]");
  if (!root) return;

  const CAPTCHA_SRC = "https://o.alicdn.com/captcha-frontend/aliyunCaptcha/AliyunCaptcha.js";
  const CAPTCHA_BOX = "zai-captcha";
  const CAPTCHA_BUTTON = "zai-captcha-button";
  const CAPTCHA_WAIT_MS = 15000;
  const NETWORK = "Could not reach Z.ai. Try again in a moment.";

  const part = (name) => root.querySelector(`[data-zs-${name}]`);

  // start_json may arrive as the object or as its JSON text.
  function initial() {
    try {
      let data = JSON.parse(document.getElementById("zai-start-state").textContent);
      if (typeof data === "string") data = JSON.parse(data);
      return data && typeof data === "object" ? data : {};
    } catch (_) {
      return {};
    }
  }

  let state = initial();
  const focusPlan = state.focus || null;
  const results = {}; // plan_id -> {kind, text}: this page's last claim answer
  const clearResults = () => { for (const k of Object.keys(results)) delete results[k]; };
  let busy = ""; // the plan being claimed
  let sending = false; // its claim request is in flight
  let link = null; // a sign-in waiting for approval: {tab, attempt, url, interval, deadline, timer}
  let refreshing = false;
  let signingOut = false;
  let loadSeq = 0;
  let loader = null;

  // replaceChildren() writes a null child as the text "null": skip empty ones.
  function fill(box, ...kids) {
    box.replaceChildren(...kids.flat().filter((kid) => kid != null && kid !== false && kid !== ""));
  }

  function h(tag, props, ...kids) {
    const el = document.createElement(tag);
    for (const [key, value] of Object.entries(props || {})) {
      if (value == null || value === false) continue;
      if (key === "class") el.className = value;
      else if (key === "onclick") el.addEventListener("click", value);
      else el.setAttribute(key, value === true ? "" : value);
    }
    el.append(...kids.flat().filter((kid) => kid != null && kid !== false && kid !== ""));
    return el;
  }

  function button(label, onclick, opts = {}) {
    return h("button", { type: "button", class: opts.cls || "btn", onclick, disabled: opts.disabled, "data-focus-key": opts.key }, label);
  }

  function setStatus(name, text, kind = "") {
    const el = part(name);
    el.textContent = text || "";
    el.classList.toggle("zs-ok", kind === "ok");
    el.classList.toggle("zs-err", kind === "err");
  }

  const when = (at) => new Date(Number(at) * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });

  // 12345678 -> "12.3M".
  function compact(n) {
    n = Number(n) || 0;
    for (const [size, unit] of [[1e9, "B"], [1e6, "M"], [1e3, "K"]]) {
      if (Math.abs(n) >= size) return `${+(n / size).toFixed(1)}${unit}`;
    }
    return String(Math.round(n));
  }

  async function request(url, body) {
    const opts = { headers: { Accept: "application/json", "X-CSRF-Token": csrfToken() } };
    if (body !== undefined) {
      opts.method = "POST";
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const res = await fetch(url, opts);
    let data = {};
    try { data = await res.json(); } catch (_) {}
    return { status: res.status, ok: res.ok, data: data && typeof data === "object" ? data : {} };
  }

  const signedIn = () => Boolean(state.linked && !state.linked.expired);

  async function reload() {
    const seq = ++loadSeq;
    try {
      const res = await request("/zai/start/state");
      if (seq !== loadSeq) return;
      if (res.ok) {
        if (state.linked?.linked_at !== res.data.linked?.linked_at) clearResults();
        state = res.data;
      }
    } catch (_) {}
    if (seq === loadSeq) render();
  }

  // —— Step 1: the Z.ai account ——

  function drawAccount() {
    const box = part("account");
    if (link) {
      fill(box, 
        h("p", null, "Waiting for you to approve on chat.z.ai…"),
        link.url && !link.tab ? h("p", null, h("a", { href: link.url, target: "_blank", rel: "noopener" }, "Open chat.z.ai to approve")) : null,
        h("div", { class: "zs-act" }, button("Cancel", cancelLink, { cls: "btn ghost", key: "cancel" })),
      );
      return;
    }
    const linked = state.linked;
    if (linked && !linked.expired) {
      fill(box, h("div", { class: "zs-row" },
        h("p", null, "Signed in as ", h("span", { class: "zs-email" }, linked.email || "your Z.ai account")),
        h("div", { class: "zs-act" }, button("Sign out", signOut, { cls: "btn ghost sm", key: "signout", disabled: signingOut }))));
      return;
    }
    fill(box, 
      h("p", null, linked ? linked.error || "Your Z.ai sign-in expired." : "Sign in with the Z.ai account the tokens should go to."),
      h("div", { class: "zs-act" }, button(linked ? "Sign in again" : "Sign in with Z.ai", signIn, { key: "signin", disabled: !state.enabled })),
    );
  }

  async function signIn() {
    if (link) return;
    // Opened inside the click, or a popup blocker stops it; pointed at Z.ai below.
    const tab = window.open("about:blank", "_blank");
    const current = { tab, attempt: null, url: "", interval: 5, deadline: 0, timer: 0 };
    link = current;
    setStatus("account-status", "");
    render();
    let res = null;
    try { res = await request("/zai/start/link", {}); } catch (_) {}
    if (link !== current) {
      cancelAttempt(res?.data?.attempt);
      return;
    }
    if (!res || !res.ok || !res.data.authorize_url || !res.data.attempt) {
      tab?.close();
      link = null;
      setStatus("account-status", res?.data?.error || NETWORK, "err");
      render();
      return;
    }
    const data = res.data;
    Object.assign(link, {
      attempt: data.attempt,
      url: data.authorize_url,
      interval: Number(data.interval) || 5,
      deadline: Date.now() + (Number(data.expires_in) || 900) * 1000,
    });
    if (tab && !tab.closed) {
      try {
        tab.opener = null;
        tab.location.href = data.authorize_url;
      } catch (_) {
        link.tab = null;
      }
    } else link.tab = null;
    render();
    window.fuseAnnounce?.("Waiting for you to approve on chat.z.ai");
    nextPoll(link.interval);
  }

  function nextPoll(seconds) {
    if (!link) return;
    window.clearTimeout(link.timer);
    link.timer = window.setTimeout(poll, Math.max(1, Number(seconds) || link.interval) * 1000);
  }

  const LINK_ERRORS = { 410: "The sign-in expired. Try again.", 409: "A newer sign-in replaced this one.", 400: "Z.ai did not approve the sign-in." };

  async function poll() {
    const current = link;
    if (!current) return;
    if (Date.now() > current.deadline) return endLink(LINK_ERRORS[410], "err");
    let res = null;
    try { res = await request("/zai/start/link/poll", { attempt: current.attempt }); } catch (_) {}
    if (link !== current) return;
    // A network blip is not an answer: ask again.
    if (!res || res.data.pending) return nextPoll(res?.data?.retry_after);
    if (res.data.ok) {
      clearResults();
      endLink("", "ok");
      await reload();
      return;
    }
    endLink(res.data.error || LINK_ERRORS[res.status] || LINK_ERRORS[400], "err");
  }

  function endLink(text, kind) {
    if (link) window.clearTimeout(link.timer);
    link = null;
    setStatus("account-status", text, kind);
    render();
  }

  function cancelAttempt(attempt) {
    if (attempt) request("/zai/start/link/cancel", { attempt }).catch(() => {});
  }

  function cancelLink() {
    const current = link;
    if (!current) return;
    current.tab?.close();
    endLink("Sign-in cancelled.");
    cancelAttempt(current.attempt);
  }

  async function signOut() {
    if (signingOut) return;
    signingOut = true;
    loadSeq += 1;
    render();
    try {
      await request("/zai/start/unlink", {});
      clearResults();
      setStatus("account-status", "Signed out.");
    } catch (_) {
      setStatus("account-status", NETWORK, "err");
    }
    try {
      await reload();
    } finally {
      signingOut = false;
      render();
    }
  }

  // —— Step 2: claim ——

  const CLAIM_TEXT = {
    claimed: ["ok", "Claimed. The tokens are on your Z.ai account."],
    already: ["ok", "Already on your account"],
    captcha: ["err", "The security check failed, try again"],
    retry: ["err", NETWORK],
    signin: ["err", "Your Z.ai sign-in ended. Sign in again, then claim."],
  };

  function claimResult(promo) {
    const local = results[promo.plan_id];
    if (local) return local;
    const claim = promo.claim;
    if (!claim) return null;
    if (claim.status === "failed") return { kind: "err", text: claim.message || "Z.ai refused the claim." };
    const [kind, text] = CLAIM_TEXT[claim.status] || [];
    return text ? { kind, text } : null;
  }

  function drawPromos() {
    const box = part("promos");
    const promos = (Array.isArray(state.promos) ? state.promos : []).slice();
    if (!promos.length) {
      fill(box, h("p", null, "No free-token offers right now. Fuse checks every 6 hours and shows a notice in chat when one starts."));
      return;
    }
    const rank = (p) => (p.open ? 2 : 0) + (p.plan_id === focusPlan ? 1 : 0);
    promos.sort((a, b) => rank(b) - rank(a));
    const anyOpen = promos.some((p) => p.open);
    const hint = !anyOpen ? null
      : !state.captcha ? h("p", { class: "zs-muted" }, "Claims are unavailable right now. Try again later.")
      : !signedIn() ? h("p", { class: "zs-muted" }, "Sign in with Z.ai first (step 1).")
      : null;
    fill(box, 
      hint,
      h("ul", { class: "zs-list" }, promos.map((promo) => {
        const result = claimResult(promo);
        const claiming = busy === promo.plan_id;
        const canClaim = promo.open && signedIn() && state.captcha && !busy;
        return h("li", { class: `zs-promo${promo.open ? " is-open" : ""}${promo.plan_id === focusPlan ? " is-focus" : ""}`, "data-plan": promo.plan_id },
          h("h3", null, promo.name || promo.plan_id),
          promo.summary ? h("p", { class: "zs-summary" }, promo.summary) : null,
          promo.description ? h("p", null, promo.description) : null,
          result ? h("p", { class: result.kind === "ok" ? "zs-ok" : "zs-err" }, result.text)
            : promo.open ? null : h("p", { class: "zs-muted" }, "Not open for your account right now."),
          promo.open ? h("div", { class: "zs-act" },
            button(claiming ? "Claiming…" : "Claim", () => claim(promo.plan_id), { disabled: !canClaim, key: "claim:" + promo.plan_id })) : null);
      })),
      state.checked_at ? h("p", { class: "zs-meta" }, `Checked ${when(state.checked_at)}`) : null,
    );
  }

  function loadCaptcha() {
    if (!loader) {
      window.AliyunCaptchaConfig = { region: state.captcha.region, prefix: state.captcha.prefix };
      loader = new Promise((resolve, reject) => {
        const script = document.createElement("script");
        script.src = CAPTCHA_SRC;
        script.async = true;
        script.onload = () => (typeof window.initAliyunCaptcha === "function" ? resolve() : reject(new Error("captcha missing")));
        script.onerror = () => reject(new Error("captcha did not load"));
        document.head.append(script);
      }).catch((err) => {
        loader = null;
        throw err;
      });
    }
    return loader;
  }

  // A proof works once, so every claim starts a fresh check: a new trigger
  // button (dropping the last one's listeners) bound by a new init.
  async function runCaptcha(planId) {
    const linkedAt = state.linked.linked_at;
    await loadCaptcha();
    const cfg = state.captcha;
    const old = document.getElementById(CAPTCHA_BUTTON);
    const trigger = old.cloneNode(true);
    old.replaceWith(trigger);
    document.getElementById(CAPTCHA_BOX).replaceChildren();
    const failed = () => {
      if (busy === planId && !sending) finish(planId, { status: "captcha" });
    };
    await new Promise((resolve, reject) => {
      const timer = window.setTimeout(() => reject(new Error("captcha timed out")), CAPTCHA_WAIT_MS);
      window.initAliyunCaptcha({
        SceneId: cfg.scene_id,
        region: cfg.region,
        prefix: cfg.prefix,
        mode: "popup",
        language: "en",
        showErrorTip: false,
        element: "#" + CAPTCHA_BOX,
        button: "#" + CAPTCHA_BUTTON,
        getInstance() {
          window.clearTimeout(timer);
          resolve();
        },
        success(param) { send(planId, param, linkedAt); },
        // A failed invisible check is followed by the slider popup: the
        // attempt goes on; onClose or onError ends it.
        fail() {},
        onError: failed,
        // The slider popup closed without an answer.
        onClose() {
          if (busy === planId && !sending) {
            busy = "";
            render();
          }
        },
      });
    });
    trigger.click();
  }

  async function claim(planId) {
    if (busy || !state.captcha || !signedIn()) return;
    busy = planId;
    delete results[planId];
    setStatus("claim-status", "");
    render();
    try {
      await runCaptcha(planId);
    } catch (_) {
      if (busy === planId && !sending) finish(planId, { status: "captcha" });
    }
  }

  async function send(planId, captcha, linkedAt) {
    if (busy !== planId || sending) return;
    sending = true;
    render();
    let res = null;
    try { res = await request("/zai/start/claim", { plan_id: planId, captcha, linked_at: linkedAt }); } catch (_) {}
    sending = false;
    if (state.linked?.linked_at !== linkedAt) {
      busy = "";
      render();
      return;
    }
    finish(planId, res?.data?.status ? res.data : { status: "retry" });
  }

  function finish(planId, data) {
    busy = "";
    const [kind, fallback] = data.status === "failed"
      ? ["err", "Z.ai refused the claim."]
      : CLAIM_TEXT[data.status] || CLAIM_TEXT.retry;
    const text = kind === "err" && data.message ? data.message : fallback;
    results[planId] = { kind, text };
    if (data.balance) state.balance = data.balance;
    window.fuseAnnounce?.(text, kind === "err");
    render();
    if (data.status === "signin") {
      reload().then(() => root.querySelector('[data-focus-key="signin"]')?.focus());
    } else if (data.status === "claimed" || data.status === "already" || data.status === "failed") {
      reload();
    }
  }

  // —— Step 3: what is left ——

  function drawBalance() {
    const box = part("balance");
    const refresh = part("refresh");
    refresh.hidden = !signedIn();
    refresh.disabled = refreshing;
    refresh.textContent = refreshing ? "Refreshing…" : "Refresh";
    const buckets = Array.isArray(state.balance?.buckets) ? state.balance.buckets : [];
    if (!buckets.length) {
      fill(box, h("p", { class: "zs-muted" }, signedIn() ? "No free tokens on your account yet." : "Sign in with Z.ai to see your free tokens."));
      return;
    }
    const now = Date.now() / 1000;
    fill(box, h("ul", { class: "zs-list" }, buckets.map((b) => {
      const total = Number(b.total) || 0;
      const left = Math.max(0, Number(b.remaining) || 0);
      const pct = total > 0 ? Math.max(0, Math.min(100, (left / total) * 100)) : 0;
      const times = [];
      if (b.starts_at && b.starts_at > now) times.push(`Usable from ${when(b.starts_at)}`);
      else if (b.resets_at) times.push(`Resets ${when(b.resets_at)}`);
      if (b.expires_at) times.push(`Expires ${when(b.expires_at)}`);
      const models = Array.isArray(b.models) ? b.models.filter((m) => m && m !== b.model) : [];
      const bar = h("div", { class: "zs-bar", role: "img", "aria-label": `${Math.round(pct)}% left` }, h("i"));
      bar.firstChild.style.width = pct + "%";
      return h("li", { class: `zs-bucket${b.usable === false ? " is-off" : ""}` },
        h("div", { class: "zs-row" },
          h("h3", null, b.model || "GLM"),
          h("p", { class: "zs-left" }, `${compact(left)} of ${compact(total)} left`)),
        bar,
        models.length ? h("p", { class: "zs-meta" }, "Also for " + models.join(", ")) : null,
        times.length ? h("p", { class: "zs-meta" }, times.join(" · ")) : null);
    })));
  }

  async function refreshBalance() {
    if (refreshing) return;
    refreshing = true;
    const seq = ++loadSeq;
    setStatus("balance-status", "");
    render();
    let res = null;
    try { res = await request("/zai/start/balance", {}); } catch (_) {}
    refreshing = false;
    if (seq === loadSeq && res?.ok && res.data.balance) {
      loadSeq += 1;
      state.balance = res.data.balance;
    } else if (seq === loadSeq) {
      setStatus("balance-status", res?.data?.error || NETWORK, "err");
    }
    render();
  }

  // —— Page ——

  // Redraws keep keyboard focus on the same control.
  function render() {
    const key = document.activeElement?.closest?.("[data-zai-start] [data-focus-key]")?.dataset.focusKey;
    const enabled = Boolean(state.enabled);
    part("off").hidden = enabled;
    part("steps").hidden = !enabled;
    if (enabled) {
      drawAccount();
      drawPromos();
      drawBalance();
      part("how").hidden = !signedIn();
      part("own-key").hidden = Boolean(state.own_key);
    }
    if (key) root.querySelector(`[data-focus-key="${CSS.escape(key)}"]`)?.focus({ preventScroll: true });
  }

  part("refresh").addEventListener("click", refreshBalance);
  window.addEventListener("pagehide", () => {
    if (link) window.clearTimeout(link.timer);
  });
  render();
  if (focusPlan) root.querySelector(`.zs-promo[data-plan="${CSS.escape(String(focusPlan))}"]`)?.scrollIntoView({ block: "center" });
})();
