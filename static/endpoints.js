// User endpoints on Sources and on the admin page (app/endpoints.py): the
// user's own inference servers, the ones others share with them, and the
// admin's approval queue, drawn from #endpoints-data into the
// [data-endpoints-mount] the template leaves. Every change posts JSON to
// app/web/source_routes/endpoints.py and reloads the page; the message to
// show after the reload waits in sessionStorage.
(function () {
  const mount = document.querySelector("[data-endpoints-mount]");
  const source = document.getElementById("endpoints-data");
  if (!mount || !source) return;
  let data;
  try {
    data = JSON.parse(source.textContent || "{}");
  } catch (_) {
    return;
  }
  if (!data || !data.enabled) return;

  const FLASH = "fuse.endpoints.flash";
  const SAVED = "Saved. Leave blank to keep it";
  const MAX_HEADERS = 8;
  const kinds = Array.isArray(data.kinds) ? data.kinds : [];
  const kindLabel = (id) => (kinds.find((k) => k.id === id) || {}).label || "";
  let dialogSeq = 0;

  function h(tag, attrs, ...kids) {
    const el = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([key, value]) => {
      if (value == null || value === false) return;
      if (key === "class") el.className = value;
      else if (key === "text") el.textContent = value;
      else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
      else el.setAttribute(key, value === true ? "" : String(value));
    });
    kids.flat().forEach((kid) => {
      if (kid != null && kid !== false) el.append(kid instanceof Node ? kid : String(kid));
    });
    return el;
  }

  function csrf() {
    const meta = document.querySelector('meta[name="csrf-token"]');
    return (meta && meta.getAttribute("content")) || "";
  }

  // GET without a body, POST with one; an error carries the server's words
  // and whatever else it sent (a failed save sends its checks).
  async function api(path, body) {
    const res = await fetch(path, {
      method: body === undefined ? "GET" : "POST",
      credentials: "same-origin",
      headers: body === undefined
        ? { Accept: "application/json" }
        : { Accept: "application/json", "Content-Type": "application/json", "X-CSRF-Token": csrf() },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    let out = {};
    try {
      out = await res.json();
    } catch (_) {
      /* not JSON: an error page */
    }
    if (!res.ok) {
      const err = new Error(out.error === "auth" ? "You were signed out. Sign in again." : out.error || "Something went wrong (" + res.status + "). Try again.");
      err.data = out;
      throw err;
    }
    return out;
  }

  function reloadWith(id, text) {
    try {
      sessionStorage.setItem(FLASH, JSON.stringify({ id: id || null, text }));
    } catch (_) {
      /* private mode: no message after the reload */
    }
    location.reload();
  }

  function takeFlash() {
    try {
      const flash = JSON.parse(sessionStorage.getItem(FLASH) || "null");
      sessionStorage.removeItem(FLASH);
      return flash && flash.text ? flash : null;
    } catch (_) {
      return null;
    }
  }

  function callout(kind, text) {
    return h("p", { class: "callout " + kind, role: kind === "fault" ? "alert" : "status", text });
  }

  function toast(msg) {
    if (window.fuseUI && window.fuseUI.toast) window.fuseUI.toast({ key: "endpoints", kind: "err", title: "Endpoints", msg });
  }

  // Runs one change: the button waits, a failure shows in slot (or a toast).
  async function run(button, slot, fn) {
    if (button) button.disabled = true;
    if (slot) slot.replaceChildren();
    try {
      await fn();
    } catch (err) {
      if (slot) slot.replaceChildren(callout("fault", err.message));
      else toast(err.message);
      if (button) button.disabled = false;
    }
  }

  function when(iso) {
    const date = new Date(iso);
    return iso && !Number.isNaN(date.getTime())
      ? date.toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" })
      : iso || "";
  }

  function people(n) {
    return n === 1 ? "1 person uses it" : n + " people use it";
  }

  function checkList(checks) {
    if (!Array.isArray(checks) || !checks.length) return h("p", { class: "ep-note", text: "No checks have run yet." });
    return h("ul", { class: "ep-checks" }, checks.map((c) => {
      const state = c.ok ? "is-ok" : c.optional ? "is-warn" : "is-fail";
      return h("li", { class: state },
        h("span", { class: "ep-check-mark", "aria-hidden": "true", text: c.ok ? "✓" : c.optional ? "–" : "✕" }),
        h("b", { text: c.name }),
        h("span", { class: "visually-hidden", text: c.ok ? ": passed. " : ": failed. " }),
        h("span", { class: "ep-check-detail", text: (c.detail || "") + (c.optional ? " (optional)" : "") }));
    }));
  }

  // Facts side by side; the .facts gap separates them.
  function facts(...items) {
    return h("p", { class: "ep-meta facts" }, items.filter(Boolean).map((item) => h("span", {}, item)));
  }

  function section(label, ...kids) {
    return h("div", { class: "ep-section" }, h("p", { class: "ep-label", text: label }), kids);
  }

  // The last checks fold while they pass; a failed one shows.
  function checksBlock(checks) {
    if (!Array.isArray(checks) || !checks.length) return section("Checks", checkList(checks));
    const failed = checks.filter((c) => !c.ok && !c.optional).length;
    return h("details", { class: "ep-models", open: failed > 0 },
      h("summary", { text: failed ? failed + " of " + checks.length + " checks failed" : "Checks passed" }),
      h("div", { class: "ep-models-body" }, checkList(checks)));
  }

  // A dialog in the page's look, made when opened and dropped when closed.
  function openDialog(opts) {
    const id = "ep-dialog-" + ++dialogSeq;
    const heading = h("h2", { id, tabindex: "-1", text: opts.title });
    const step = h("span", { class: "ep-dim" });
    const close = h("button", { type: "button", class: "btn ghost sm", text: "Close", "aria-label": "Close" });
    const body = h("div", { class: "ep-dialog-body" });
    const actions = h("div", { class: "modal-actions" });
    const dialog = h("dialog", { class: "modal ep-dialog" + (opts.wide ? " is-wide" : ""), "aria-labelledby": id },
      h("div", { class: "modal-shell" }, h("header", { class: "modal-head" }, h("div", { class: "facts" }, heading, step), close), body, actions));
    const opener = document.activeElement;
    close.addEventListener("click", () => dialog.close());
    if (!opts.keepOnBackdrop) dialog.addEventListener("click", (event) => { if (event.target === dialog) dialog.close(); });
    dialog.addEventListener("close", () => {
      dialog.remove();
      if (opener && opener.isConnected && typeof opener.focus === "function") opener.focus();
    });
    document.body.append(dialog);
    dialog.showModal();
    return { dialog, heading, step, body, actions };
  }

  // A model switch per row: on puts it in this user's model picker.
  function modelsBlock(id) {
    const body = h("div", { class: "ep-models-body" }, h("p", { class: "ep-note", text: "Loading…" }));
    const box = h("details", { class: "ep-models" }, h("summary", { text: "Models in your picker" }), body);
    let loaded = false;
    box.addEventListener("toggle", async () => {
      if (!box.open || loaded) return;
      loaded = true;
      try {
        const rows = (await api("/sources/endpoints/" + id + "/models")).models || [];
        body.replaceChildren(rows.length
          ? h("ul", { class: "ep-model-list" }, rows.map(modelRow))
          : h("p", { class: "ep-note", text: "No models listed. The server may be off or still starting." }));
      } catch (err) {
        loaded = false;
        body.replaceChildren(callout("fault", err.message));
      }
    });
    return box;
  }

  function modelRow(m) {
    const name = String(m.id).replace(/^ep\/[^/]+\//, "");
    const input = h("input", { type: "checkbox", role: "switch", checked: Boolean(m.on), "aria-label": "Show " + name + " in my model picker" });
    input.addEventListener("change", async () => {
      const want = input.checked;
      input.disabled = true;
      try {
        input.checked = Boolean((await api("/sources/models/endpoint", { model: m.id, on: want })).on);
      } catch (err) {
        input.checked = !want;
        toast(err.message);
      } finally {
        input.disabled = false;
      }
    });
    return h("li", {}, h("label", { class: "ep-model", title: m.id }, h("span", { class: "or-toggle" }, input), h("span", { class: "ep-model-name", text: name })));
  }

  // --- The setup wizard --------------------------------------------------

  const AUTH = [
    { id: "none", label: "None", hint: "The server takes no key." },
    { id: "bearer", label: "API key", hint: "Most servers. Sends Authorization: Bearer <key>." },
    { id: "xapikey", label: "x-api-key header", hint: "Sends the key in an x-api-key header." },
    { id: "cloudflare", label: "Cloudflare Access service token", hint: "Sends CF-Access-Client-Id and CF-Access-Client-Secret." },
    { id: "custom", label: "Custom headers", hint: "Any headers you name, up to " + MAX_HEADERS + "." },
  ];
  const TITLES = ["What are you running?", "Where is it?", "How does it sign in?", "Test and save"];

  // Which sign-in a saved endpoint uses, from its header names.
  function authOf(settings) {
    const plain = settings.headers || [];
    const secret = (settings.secret_names || []).map((n) => n.toLowerCase()).sort().join(",");
    if (plain.length) return "custom";
    if (!secret) return "none";
    if (secret === "authorization") return "bearer";
    if (secret === "x-api-key") return "xapikey";
    if (secret === "cf-access-client-id,cf-access-client-secret") return "cloudflare";
    return "custom";
  }

  function wizard(view) {
    const saved = view ? view.latest || {} : {};
    // Secret names as stored, by lower case: a blank value keeps that one.
    const stored = new Map((saved.secret_names || []).map((n) => [n.toLowerCase(), n]));
    const st = {
      step: 1,
      kind: saved.kind || "",
      url: saved.url || "",
      auth: view ? authOf(saved) : "none",
      key: "",
      cfId: "",
      cfSecret: "",
      rows: (saved.headers || []).map((x) => ({ name: x.name, value: x.value, secret: false }))
        .concat((saved.secret_names || []).map((n) => ({ name: n, value: "", secret: true, saved: true }))),
      name: saved.name || "",
      named: Boolean(view),
      checks: null,
      checkedFor: "",
    };
    if (!st.rows.length) st.rows.push({ name: "", value: "", secret: true });
    const d = openDialog({ title: view ? "Edit endpoint" : "Add endpoint", wide: true, keepOnBackdrop: true });
    const error = h("div", { class: "ep-wizard-error" });
    let testSeq = 0;

    const secretHeader = (name, value) => ({ name: stored.get(name.toLowerCase()) || name, value, secret: true });
    function headers() {
      if (st.auth === "bearer") {
        const key = st.key.trim().replace(/^bearer\s+/i, "");
        return [secretHeader("Authorization", key ? "Bearer " + key : "")];
      }
      if (st.auth === "xapikey") return [secretHeader("x-api-key", st.key.trim())];
      if (st.auth === "cloudflare") return [secretHeader("CF-Access-Client-Id", st.cfId.trim()), secretHeader("CF-Access-Client-Secret", st.cfSecret.trim())];
      if (st.auth === "custom") {
        return st.rows.filter((r) => r.name.trim() || r.value.trim()).map((r) => ({ name: r.name.trim(), value: r.value, secret: r.secret }));
      }
      return [];
    }
    const payload = () => ({
      ...(view ? { id: view.id } : {}),
      name: st.name.trim() || kindLabel(st.kind),
      kind: st.kind,
      url: st.url.trim(),
      headers: headers(),
    });
    const testedAs = () => JSON.stringify([st.kind, st.url.trim(), headers()]);

    function problem(step) {
      if (step === 1 && !st.kind) return "Pick what the server runs.";
      if (step === 2) {
        if (!st.url.trim()) return "Enter the server's address.";
        if (!/^https:\/\//i.test(st.url.trim())) return "The address must start with https://.";
      }
      if (step === 3) {
        const list = headers();
        if (list.length > MAX_HEADERS) return "Use at most " + MAX_HEADERS + " headers.";
        for (const item of list) {
          if (!/^[A-Za-z0-9-]{1,64}$/.test(item.name)) return "Header names may use letters, digits and hyphens only.";
          if (item.secret && !item.value.trim() && !stored.has(item.name.toLowerCase())) {
            return st.auth === "custom" ? "Enter the value of " + item.name + "." : "Enter the " + (st.auth === "cloudflare" ? "client ID and secret." : "key.");
          }
        }
      }
      if (step === 4 && !st.name.trim()) return "Give the endpoint a name.";
      return "";
    }

    function go(step) {
      if (step > st.step) {
        for (let s = st.step; s < step; s += 1) {
          const why = problem(s);
          if (why) {
            error.replaceChildren(callout("fault", why));
            return;
          }
        }
      }
      st.step = step;
      draw();
    }

    function stepKind() {
      return h("div", { class: "ep-tiles", role: "radiogroup", "aria-label": "Server software" }, kinds.map((k) =>
        h("label", { class: "ep-tile" },
          h("input", {
            type: "radio", name: "ep-kind", value: k.id, checked: st.kind === k.id,
            onchange: () => {
              if (!st.named) st.name = k.label;
              st.kind = k.id;
              error.replaceChildren();
            },
          }),
          h("span", { text: k.label }))));
    }

    function stepUrl() {
      const kind = kinds.find((k) => k.id === st.kind) || {};
      const input = h("input", { type: "url", inputmode: "url", value: st.url, placeholder: kind.example || "https://", autocomplete: "off", spellcheck: "false" });
      input.addEventListener("input", () => { st.url = input.value; });
      return [
        h("label", {}, "Server address", input),
        h("p", { class: "ep-note", text: "The address that ends in /v1." }),
        kind.tip ? h("p", { class: "ep-note", text: kind.tip }) : null,
      ];
    }

    function secretField(label, prop, header) {
      const input = h("input", {
        type: "password", value: st[prop], autocomplete: "new-password", spellcheck: "false",
        placeholder: stored.has(header.toLowerCase()) ? SAVED : "",
      });
      input.addEventListener("input", () => { st[prop] = input.value; });
      return h("label", {}, label, input);
    }

    function headerRows() {
      const list = h("div", { class: "ep-hrows" });
      const add = h("button", { type: "button", class: "btn ghost sm", text: "Add header" });
      function paint() {
        list.replaceChildren(...st.rows.map((row, i) => {
          const n = i + 1;
          const name = h("input", { class: "ep-hname", value: row.name, placeholder: "Header name", "aria-label": "Header " + n + " name", autocomplete: "off", spellcheck: "false" });
          const value = h("input", {
            class: "ep-hval", type: row.secret ? "password" : "text", value: row.value,
            placeholder: row.secret && row.saved ? SAVED : "Value", "aria-label": "Header " + n + " value",
            autocomplete: row.secret ? "new-password" : "off", spellcheck: "false",
          });
          const secret = h("input", { type: "checkbox", checked: row.secret });
          const remove = h("button", { type: "button", class: "btn ghost sm", text: "Remove", "aria-label": "Remove header " + n });
          name.addEventListener("input", () => { row.name = name.value; });
          value.addEventListener("input", () => { row.value = value.value; });
          secret.addEventListener("change", () => {
            row.secret = secret.checked;
            value.type = row.secret ? "password" : "text";
          });
          remove.addEventListener("click", () => {
            st.rows.splice(i, 1);
            paint();
            add.focus();
          });
          return h("div", { class: "ep-hrow" }, name, value, h("label", { class: "check ep-hsecret" }, secret, h("span", { text: "Secret" })), remove);
        }));
        add.disabled = st.rows.length >= MAX_HEADERS;
      }
      add.addEventListener("click", () => {
        st.rows.push({ name: "", value: "", secret: true });
        paint();
        const last = list.lastElementChild && list.lastElementChild.querySelector("input");
        if (last) last.focus();
      });
      paint();
      return [h("p", { class: "ep-note", text: "Fuse stores secret values encrypted and never shows them again." }), list, h("div", {}, add)];
    }

    function authFields() {
      if (st.auth === "bearer" || st.auth === "xapikey") return [secretField("API key", "key", st.auth === "bearer" ? "Authorization" : "x-api-key")];
      if (st.auth === "cloudflare") {
        return [
          secretField("Client ID", "cfId", "CF-Access-Client-Id"),
          secretField("Client secret", "cfSecret", "CF-Access-Client-Secret"),
          h("p", { class: "ep-note", text: "Make a service token in Cloudflare Zero Trust, under Access, Service auth, and allow it in the application's policy." }),
        ];
      }
      if (st.auth === "custom") return headerRows();
      return [h("p", { class: "ep-note", text: "Anyone who finds the address can use the server. Put a key on it if you can." })];
    }

    function stepAuth() {
      const fields = h("div", { class: "ep-auth-fields" }, authFields());
      const options = h("div", { class: "share-group", role: "radiogroup", "aria-label": "Sign-in" }, AUTH.map((a) =>
        h("label", { class: "share-option" },
          h("input", {
            type: "radio", name: "ep-auth", value: a.id, checked: st.auth === a.id,
            onchange: () => {
              st.auth = a.id;
              error.replaceChildren();
              fields.replaceChildren(...authFields());
            },
          }),
          h("span", {}, h("b", { text: a.label }), h("small", { text: a.hint })))));
      return [options, fields];
    }

    function testView(checks, ok) {
      return [
        callout(ok ? "ok" : "fault", ok ? "The test passed." : "Some checks failed. Fix the address or sign-in and test again."),
        checkList(checks),
      ];
    }

    async function test(button, out) {
      const target = testedAs();
      const seq = ++testSeq;
      button.disabled = true;
      out.replaceChildren(h("p", { class: "ep-note pulse", text: "Testing the server, up to a minute…" }));
      try {
        const res = await api("/sources/endpoints/check", payload());
        if (seq !== testSeq || target !== testedAs()) return;
        st.checks = res;
        st.checkedFor = target;
        out.replaceChildren(...testView(res.checks, res.ok));
        const saveButton = d.actions.querySelector(".btn:not(.ghost)");
        if (saveButton && st.step === 4) saveButton.disabled = !res.ok;
      } catch (err) {
        if (seq !== testSeq || target !== testedAs()) return;
        out.replaceChildren(callout("fault", err.message));
      } finally {
        if (seq === testSeq) button.disabled = false;
      }
    }

    function stepTest() {
      const name = h("input", { value: st.name, maxlength: "60", autocomplete: "off" });
      name.addEventListener("input", () => {
        st.name = name.value;
        st.named = true;
      });
      const out = h("div", { class: "ep-test", "aria-live": "polite" }, st.checks ? testView(st.checks.checks, st.checks.ok) : null);
      const again = h("button", { type: "button", class: "btn ghost sm", text: "Test again" });
      again.addEventListener("click", () => test(again, out));
      if (st.checkedFor !== testedAs()) test(again, out);
      return [
        h("label", {}, "Name", name),
        h("div", { class: "ep-test-head" }, h("p", { class: "ep-label", text: "Test" }), again),
        out,
      ];
    }

    async function save(button) {
      if (!button || button.disabled) return;
      const why = problem(4);
      if (why) {
        error.replaceChildren(callout("fault", why));
        return;
      }
      button.disabled = true;
      button.textContent = "Saving…";
      error.replaceChildren();
      try {
        const res = await api(view ? "/sources/endpoints/" + view.id : "/sources/endpoints", payload());
        let text = "Saved.";
        if (res.status === "created" && data.approval) text = "Saved. Only you can use it until an admin approves it.";
        if (res.status === "review") {
          text = view && view.approved
            ? "Saved. Others keep the approved version until an admin approves the change."
            : "Saved. Only you can use it until an admin approves it.";
        }
        reloadWith(res.id || (view && view.id), text);
      } catch (err) {
        const checks = err.data && err.data.checks;
        error.replaceChildren(callout("fault", err.message), ...(checks ? [checkList(checks)] : []));
        button.disabled = false;
        button.textContent = "Save";
      }
    }

    function draw() {
      d.step.textContent = "Step " + st.step + " of 4";
      error.replaceChildren();
      const content = [stepKind, stepUrl, stepAuth, stepTest][st.step - 1]();
      d.body.replaceChildren(h("h3", { class: "ep-label", text: TITLES[st.step - 1] }), error, ...[].concat(content).filter(Boolean));
      const back = h("button", { type: "button", class: "btn ghost", text: "Back", onclick: () => go(st.step - 1) });
      const next = st.step < 4
        ? h("button", { type: "button", class: "btn", text: "Next", onclick: () => go(st.step + 1) })
        : h("button", { type: "button", class: "btn", text: "Save", disabled: !(st.checks?.ok && st.checkedFor === testedAs()), onclick: (event) => save(event.currentTarget) });
      d.actions.replaceChildren(...(st.step > 1 ? [back] : []), next);
      const first = st.step === 1
        ? d.body.querySelector("input:checked") || d.body.querySelector("input")
        : st.step === 3 ? d.body.querySelector("input:checked") : d.body.querySelector("input");
      (first || d.heading).focus();
    }

    // Enter in a field moves on, as a form would.
    d.body.addEventListener("keydown", (event) => {
      if (event.key !== "Enter" || event.isComposing || !(event.target instanceof HTMLInputElement)) return;
      if (event.target.type === "checkbox") return;
      event.preventDefault();
      if (st.step < 4) go(st.step + 1);
      else save(d.actions.querySelector(".btn:not(.ghost)"));
    });
    draw();
  }

  // --- Sources: the user's own endpoints ---------------------------------

  function ownStatus(v) {
    const lines = [];
    let badge;
    if (v.status === "approved") {
      if (v.mode === "chat_only") lines.push(["Approved for chats only: others get it without tools, so not in projects.", ""]);
    } else if (v.status === "rejected") {
      badge = ["Not approved", "held"];
      lines.push(["Not approved" + (v.reason ? ": " + v.reason : ".") + (v.approved ? " Others still use the approved version." : " You can still use it yourself."), "is-fault"]);
    } else if (v.status === "revoked") {
      badge = ["Approval withdrawn", "held"];
      lines.push(["An admin withdrew its approval. Only you can use it now.", "is-fault"]);
    } else if (v.approved) {
      badge = ["Waiting for approval", "cool"];
      lines.push(["Changes waiting for approval" + (v.changes && v.changes.length ? ": " + v.changes.join(", ") : "") + "; others still use the approved version.", ""]);
    } else if (data.approval) {
      badge = ["Waiting for approval", "cool"];
      lines.push(["You can use it yourself while it waits.", ""]);
    } else {
      badge = ["Checks failed", "held"];
      lines.push(["Its checks did not pass, so only you can use it. Edit it and test again.", "is-fault"]);
    }
    if (!v.enabled) lines.push(["An admin turned it off for now.", "is-fault"]);
    return { badge, lines }; // no badge: approved, the normal state
  }

  function shareBlock(v) {
    const groupId = "ep-share-" + v.id;
    // The pool sharing dialog's names, widest first.
    const options = [["picked", "People you pick"], ["private", "Nobody"]];
    if (data.share_all || v.share === "everyone") options.unshift(["everyone", "Everyone on Fuse"]);
    const slot = h("div");
    const seg = h("div", { class: "ep-seg", role: "radiogroup", "aria-labelledby": groupId + "-label" }, options.map(([value, label]) =>
      h("label", {},
        h("input", {
          type: "radio", name: groupId, value, checked: v.share === value,
          disabled: value === "everyone" && !data.share_all,
          onchange: () => run(null, slot, async () => {
            seg.querySelectorAll("input").forEach((input) => { input.disabled = true; });
            await api("/sources/endpoints/" + v.id + "/share", { share: value });
            reloadWith(v.id, value === "private" ? "Only you can use it now." : "Sharing saved.");
          }).then(() => seg.querySelectorAll("input").forEach((input) => {
            input.disabled = input.value === "everyone" && !data.share_all;
            input.checked = input.value === v.share;
          })),
        }),
        h("span", { text: label }))));
    const out = h("div", { class: "ep-section" }, h("p", { class: "ep-label", id: groupId + "-label", text: "Who else may use it" }), seg, slot);
    if (data.approval && !v.approved) out.append(h("p", { class: "ep-note", text: "Others can use it only after an admin approves it." }));
    if (v.share !== "private") out.append(h("p", { class: "ep-note", text: v.users ? people(v.users) + " besides you." : "Nobody else uses it yet." }));
    if (v.share === "picked") out.append(inviteBlock(v));
    if (v.share !== "private") out.append(termsBlock(v));
    return out;
  }

  // Limits for others, as in the pool sharing dialog: daily token caps and
  // the models they may use. The owner's own requests never count.
  function termsBlock(v) {
    const t = v.terms || {};
    const saved = t.models || [];
    const slot = h("div");
    const field = (label, value) => {
      const input = h("input", { type: "text", value: value || "", placeholder: "No limit", autocomplete: "off", spellcheck: "false" });
      return [input, h("label", { class: "share-field" }, h("span", { text: label }),
        h("span", { class: "share-input" }, input, h("small", { text: "tokens" })))];
    };
    const [person, personField] = field("Per person, per day", t.cap_person);
    const [total, totalField] = field("All together, per day", t.cap_total);
    const name = "ep-models-" + v.id;
    const radio = (value, text) => h("label", {}, h("input", { type: "radio", name, value, checked: (value === "some") === saved.length > 0 }), text);
    const list = h("ul", { class: "share-model-list" });
    const fill = (ids) => list.replaceChildren(...[...new Set([...ids, ...saved])].map((id) =>
      h("li", {}, h("label", {}, h("input", { type: "checkbox", value: id, checked: saved.includes(id) }), h("span", { text: id })))));
    fill([]);
    let loaded = false;
    const load = async () => {
      if (loaded) return;
      loaded = true;
      try {
        fill(((await api("/sources/endpoints/" + v.id + "/models")).models || []).map((r) => r.id));
      } catch (_) {
        loaded = false;
      }
    };
    const models = h("fieldset", { class: "share-group share-models" }, h("legend", { text: "Models others may use" }),
      h("div", { class: "ep-seg", role: "radiogroup", "aria-label": "Models others may use" }, radio("all", "All models"), radio("some", "Only these")),
      list);
    models.addEventListener("change", (e) => { if (e.target.value === "some") load(); });
    if (saved.length) load();
    const save = h("button", { type: "button", class: "btn sm", text: "Save limits" });
    save.addEventListener("click", () => run(save, slot, async () => {
      const some = models.querySelector('input[value="some"]').checked;
      await api("/sources/endpoints/" + v.id + "/terms", {
        cap_person: person.value, cap_total: total.value,
        models: some ? [...list.querySelectorAll("input:checked")].map((el) => el.value) : null,
      });
      reloadWith(v.id, "Limits saved.");
    }));
    const parts = [t.cap_person && t.cap_person + " a person a day", t.cap_total && t.cap_total + " a day in all",
      saved.length && saved.length + " model" + (saved.length === 1 ? "" : "s")].filter(Boolean);
    return h("details", { class: "share-terms", open: parts.length > 0 },
      h("summary", {}, h("b", { text: "Limits for others" }), h("span", { class: "share-terms-sum", text: parts.join(", ") || "None" })),
      h("div", { class: "share-terms-body" },
        h("div", { class: "share-fields" }, personField, totalField),
        h("p", { class: "share-note", text: "Write tokens as 250k or 2M. Days reset at 00:00 UTC. Your own use never counts." }),
        models,
        h("div", { class: "ep-actions" }, save), slot));
  }

  function inviteBlock(v) {
    const slot = h("div");
    const email = h("input", { type: "email", placeholder: "name@example.com", autocomplete: "off", "aria-label": "Email of the person to invite", spellcheck: "false" });
    const invite = h("button", { type: "submit", class: "btn sm", text: "Invite" });
    const form = h("form", { class: "ep-invite" }, email, invite);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (!email.value.trim()) return email.focus();
      run(invite, slot, async () => {
        const res = await api("/sources/endpoints/" + v.id + "/invite", { email: email.value.trim() });
        reloadWith(v.id, res.message || "Invited.");
      });
    });
    const invites = v.invites || [];
    const list = invites.length
      ? h("ul", { class: "ep-people", "aria-label": "People you picked" }, invites.map((p) => {
        const remove = h("button", { type: "button", class: "btn ghost sm", text: "Remove", "aria-label": "Remove " + p.email });
        remove.addEventListener("click", () => run(remove, slot, async () => {
          await api("/sources/endpoints/" + v.id + "/invite/" + p.id + "/remove", {});
          reloadWith(v.id, p.email + " can no longer use it.");
        }));
        return h("li", {}, h("span", { class: "ep-person" }, h("span", { class: "source-email", text: p.email }), p.on ? h("span", { class: "badge on", text: "Uses it" }) : null), remove);
      }))
      : h("p", { class: "ep-note", text: "Nobody added yet. Use the email they sign in with." });
    return h("div", { class: "ep-picked" }, form, slot, list);
  }

  function ownCard(v) {
    const s = v.latest || {};
    const status = ownStatus(v);
    const slot = h("div");
    const edit = h("button", { type: "button", class: "btn ghost sm", text: "Edit", "aria-label": "Edit " + s.name, onclick: () => wizard(v) });
    const del = h("button", { type: "button", class: "btn danger sm", text: "Delete", "aria-label": "Delete " + s.name });
    del.addEventListener("click", async () => {
      const ok = await window.fuseConfirm("Delete " + s.name + "? Anyone using it loses it at once.", { confirmLabel: "Delete", danger: true });
      if (ok) run(del, slot, async () => {
        await api("/sources/endpoints/" + v.id + "/delete", {});
        reloadWith(null, s.name + " was deleted.");
      });
    });
    return h("article", { class: "panel ep-card", "data-ep-id": v.id, "aria-label": s.name },
      h("div", { class: "ep-card-head" },
        h("div", { class: "ep-card-id" },
          h("h3", { class: "ep-title" }, h("span", { text: s.name }),
            status.badge ? h("span", { class: "badge " + status.badge[1], text: status.badge[0] }) : null,
            v.mode === "chat_only" && v.approved ? h("span", { class: "badge", text: "Chats only" }) : null,
            v.enabled ? null : h("span", { class: "badge off", text: "Off" })),
          facts(s.kind_label, s.host, status.badge ? "" : "Approved")),
        h("div", { class: "ep-actions" }, edit, del)),
      slot,
      status.lines.map(([text, cls]) => h("p", { class: "ep-status " + cls, text })),
      checksBlock(v.checks),
      shareBlock(v),
      modelsBlock(v.id));
  }

  // --- Sources: endpoints others share ------------------------------------

  function enableWarning(s) {
    const d = openDialog({ title: "Use " + ((s.settings || {}).name || "this endpoint") + ", shared by another user?" });
    const tick = h("input", { type: "checkbox" });
    const slot = h("div");
    const enable = h("button", { type: "button", class: "btn", text: "Turn on", disabled: true });
    const cancel = h("button", { type: "button", class: "btn ghost", text: "Cancel", onclick: () => d.dialog.close() });
    tick.addEventListener("change", () => { enable.disabled = !tick.checked; });
    enable.addEventListener("click", () => run(enable, slot, async () => {
      await api("/sources/endpoints/" + s.id + "/use", { on: true, ack: true });
      reloadWith(s.id, "Turned on. Choose below which of its models show in your picker.");
    }));
    d.dialog.classList.add("ep-warning");
    d.body.append(
      h("p", { class: "ep-warn-text", text: s.owner_email + " runs this server, not this Fuse instance, and it could be malicious. Its owner can read everything you send through it: messages, files, command output and anything in your projects. It also decides what the agent does on your machines. In projects, use Auto mode, which still reviews each action. Bypass lets this model run anything without asking." }),
      h("label", { class: "check ep-ack" }, tick, h("span", { text: "I understand the risks" })),
      slot);
    d.actions.append(enable, cancel);
    tick.focus();
  }

  function sharedCard(s) {
    const st = s.settings || {};
    const slot = h("div");
    const use = h("input", { type: "checkbox", role: "switch", checked: s.on, "aria-label": "Use " + st.name });
    use.addEventListener("change", () => {
      if (use.checked) {
        use.checked = false;
        enableWarning(s);
        return;
      }
      run(use, slot, async () => {
        await api("/sources/endpoints/" + s.id + "/use", { on: false });
        reloadWith(s.id, "Turned off. Its models left your picker.");
      }).then(() => { use.checked = s.on; });
    });
    const hide = h("button", { type: "button", class: "btn ghost sm", text: "Hide", "aria-label": "Hide " + st.name });
    hide.addEventListener("click", () => run(hide, slot, async () => {
      await api("/sources/endpoints/" + s.id + "/hide", { hidden: true });
      reloadWith(null, st.name + " is hidden. Find it under Hidden.");
    }));
    return h("article", { class: "panel ep-card", "data-ep-id": s.id, "aria-label": st.name },
      h("div", { class: "ep-card-head" },
        h("div", { class: "ep-card-id" },
          h("h3", { class: "ep-title" }, h("span", { text: st.name }),
            s.mode === "chat_only" ? h("span", { class: "badge", title: "Its owner's server is approved for chats only: projects cannot use it.", text: "Chats only" }) : null),
          facts(["Shared by ", h("span", { class: "source-email", text: s.owner_email })], st.kind_label, st.host)),
        h("div", { class: "ep-actions" },
          h("label", { class: "ep-switch" }, h("span", { class: "or-toggle" }, use), h("span", { text: s.on ? "On" : "Off" })),
          hide)),
      slot,
      s.on ? modelsBlock(s.id) : null);
  }

  function hiddenBlock(list) {
    return h("details", { class: "ep-hidden" },
      h("summary", { text: "Hidden (" + list.length + ")" }),
      h("ul", { class: "ep-people" }, list.map((s) => {
        const st = s.settings || {};
        const slot = h("div");
        const unhide = h("button", { type: "button", class: "btn ghost sm", text: "Unhide", "aria-label": "Unhide " + st.name });
        unhide.addEventListener("click", () => run(unhide, slot, async () => {
          await api("/sources/endpoints/" + s.id + "/hide", { hidden: false });
          reloadWith(s.id, st.name + " is back. It stays off until you turn it on.");
        }));
        return h("li", {}, h("span", { class: "ep-person" }, h("b", { text: st.name }), h("span", { class: "ep-meta", text: "shared by " + s.owner_email })), slot, unhide);
      })));
  }

  function renderSources() {
    const own = data.own || [];
    const shared = data.shared || [];
    const max = Number(data.max) || 0;
    const atMax = own.length >= max;
    const root = h("div", { class: "ep-root" });
    root.append(h("div", { class: "ep-bar" },
      h("h3", { class: "pool-sub" }, "Your endpoints ", h("span", { text: own.length + " of " + max })),
      h("button", { type: "button", class: "btn sm", text: "Add endpoint", disabled: atMax, "aria-describedby": atMax ? "ep-max-note" : null, onclick: () => wizard(null) })));
    if (atMax) root.append(h("p", { class: "ep-note", id: "ep-max-note", text: "Delete one to add another." }));
    if (own.length) root.append(h("div", { class: "ep-list" }, own.map(ownCard)));
    else root.append(h("section", { class: "panel" }, h("p", { class: "empty", text: "No endpoints yet. Add a llama.cpp, Ollama, vLLM or other server you run." })));
    const visible = shared.filter((s) => !s.hidden);
    const hidden = shared.filter((s) => s.hidden);
    if (shared.length) {
      root.append(h("h3", { class: "pool-sub" }, "Shared with you ", h("span", { text: String(visible.length) })));
      if (visible.length) root.append(h("div", { class: "ep-list" }, visible.map(sharedCard)));
      if (hidden.length) root.append(hiddenBlock(hidden));
    }
    return root;
  }

  // --- Admin: the approval queue -------------------------------------------

  function rejectDialog(v) {
    const d = openDialog({ title: "Reject " + ((v.latest || {}).name || "this endpoint") + "?" });
    const reason = h("textarea", { maxlength: "300", rows: "3", placeholder: "Say what to fix" });
    const slot = h("div");
    const reject = h("button", { type: "button", class: "btn danger", text: "Reject" });
    reject.addEventListener("click", () => run(reject, slot, async () => {
      await api("/admin/endpoints/" + v.id + "/reject", { reason: reason.value });
      reloadWith(v.id, "Rejected. The owner was told.");
    }));
    d.body.append(h("label", {}, "Reason (the owner sees it)", reason), slot);
    d.actions.append(reject, h("button", { type: "button", class: "btn ghost", text: "Cancel", onclick: () => d.dialog.close() }));
    reason.focus();
  }

  function adminCard(v) {
    const s = v.latest || {};
    const slot = h("div");
    const checks = h("div", { class: "ep-checks-box" }, checkList(v.checks));
    const facts = [
      ["Owner", h("span", { class: "source-email", text: v.owner_email })],
      ["Server", s.kind_label],
      ["Address", h("code", { text: s.url })],
    ];
    if (v.approved && (v.changes || []).includes("Address")) facts.push(["Approved address", h("code", { text: v.approved.url })]);
    facts.push(
      ["Plain headers", (s.headers || []).length ? h("ul", { class: "ep-plain" }, s.headers.map((x) => h("li", {}, h("code", { text: x.name + ": " + x.value })))) : "None"],
      ["Secret headers", (s.secret_names || []).length ? h("span", {}, s.secret_names.join(", "), h("span", { class: "ep-dim", text: " (values hidden)" })) : "None"]);
    if (v.approved && (v.changes || []).length) facts.push(["Changes since approval", v.changes.join(", ")]);
    if (v.status === "rejected" && v.reason) facts.push(["Reason given", v.reason]);
    facts.push(
      ["Shared with", { private: "Nobody", picked: "People the owner picks", everyone: "Everyone on Fuse" }[v.share] || v.share],
      ["People using it", String(v.users || 0)]);
    if (v.submitted_at) facts.push(["Submitted", when(v.submitted_at)]);

    const buttons = [];
    const post = (button, path, body, text) => run(button, slot, async () => {
      await api("/admin/endpoints/" + v.id + "/" + path, body);
      reloadWith(v.id, text);
    });
    if (v.status !== "approved") {
      const approve = h("button", { type: "button", class: "btn sm", text: "Approve" });
      approve.addEventListener("click", () => post(approve, "approve", { mode: "normal", version: v.review_version }, "Approved. The owner was told."));
      const chats = h("button", { type: "button", class: "btn ghost sm", text: "Approve for chats only" });
      chats.addEventListener("click", () => post(chats, "approve", { mode: "chat_only", version: v.review_version }, "Approved for chats only. The owner was told."));
      buttons.push(approve, chats);
    }
    if (v.status === "pending") buttons.push(h("button", { type: "button", class: "btn ghost sm", text: "Reject", onclick: () => rejectDialog(v) }));
    if (v.approved) {
      const revoke = h("button", { type: "button", class: "btn danger sm", text: "Withdraw approval" });
      revoke.addEventListener("click", async () => {
        const ok = await window.fuseConfirm("Withdraw the approval of " + s.name + "? Only its owner can use it until you approve it again.", { confirmLabel: "Withdraw approval", danger: true });
        if (ok) post(revoke, "revoke", {}, "Approval withdrawn. The owner was told.");
      });
      buttons.push(revoke);
    }
    const recheck = h("button", { type: "button", class: "btn ghost sm", text: "Run checks again" });
    recheck.addEventListener("click", () => run(recheck, slot, async () => {
      checks.replaceChildren(h("p", { class: "ep-note pulse", text: "Testing the server…" }));
      try {
        const res = await api("/admin/endpoints/" + v.id + "/check", {});
        checks.replaceChildren(callout(res.ok ? "ok" : "fault", res.ok ? "Every check passed." : "Some checks failed."), checkList(res.checks));
      } catch (err) {
        checks.replaceChildren(checkList(v.checks));
        throw err;
      }
      recheck.disabled = false;
    }));
    buttons.push(recheck);

    const status = { approved: ["Approved", "on"], rejected: ["Not approved", "held"], revoked: ["Approval withdrawn", "held"] }[v.status] || ["Waiting for approval", "cool"];
    return h("article", { class: "ep-card", "data-ep-id": v.id, "aria-label": s.name },
      h("div", { class: "ep-card-head" },
        h("div", { class: "ep-card-id" },
          h("h3", { class: "ep-title" }, h("span", { text: s.name }),
            h("span", { class: "badge " + status[1], text: v.approved && v.status === "pending" ? "Change waiting" : status[0] }),
            v.approved && v.mode === "chat_only" ? h("span", { class: "badge", text: "Chats only" }) : null,
            v.enabled ? null : h("span", { class: "badge off", text: "Off" })))),
      slot,
      h("dl", { class: "ep-facts" }, facts.flatMap(([label, value]) => [h("dt", { text: label }), h("dd", {}, value)])),
      section("Checks", checks),
      h("div", { class: "ep-actions" }, buttons));
  }

  function renderAdmin() {
    const rows = data.rows || [];
    if (!rows.length) return h("p", { class: "empty", text: "No user endpoints yet." });
    const waiting = rows.filter((v) => v.status === "pending").length;
    return h("div", { class: "ep-root" },
      h("p", { class: "ep-note", text: waiting ? waiting + " waiting for approval." : "Nothing waiting for approval." }),
      h("div", { class: "ep-list" }, rows.map(adminCard)));
  }

  mount.replaceChildren(mount.dataset.endpointsMount === "admin" ? renderAdmin() : renderSources());
  const flash = takeFlash();
  if (flash) {
    const card = flash.id != null && mount.querySelector('[data-ep-id="' + Number(flash.id) + '"]');
    const note = callout("ok", flash.text);
    if (card) card.querySelector(".ep-card-head").after(note);
    else mount.prepend(note);
    note.scrollIntoView({ block: "nearest" });
  }
})();
