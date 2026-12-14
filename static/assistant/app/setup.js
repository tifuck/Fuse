// First-run setup (docs/assistant.md › Page): one screen per step with
// progress, skippable at any point. Each step saves what it changed as the
// user moves on; the last one sets setup_done.
import { render, catalog } from "../avatar/render.js";
import { STEPS, go, isLast, markSaved, progress, shuffleLook, startFlow, stepId, stepPatch } from "./setup-flow.js";
import { mountPicker } from "./picker.js";
import { featuresField, involvementField, levelField, quietField, readSettings } from "./forms.js";
import { esc } from "./md.js";
import { ICONS } from "./cards.js";

export function runSetup(ctx) {
  if (document.querySelector(".as-setup")) return;
  let flow = startFlow(ctx.profile());
  let chain = Promise.resolve();
  const failed = new Set();
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

  const box = document.createElement("div");
  box.className = "as-setup";
  box.setAttribute("role", "dialog");
  box.setAttribute("aria-modal", "true");
  box.setAttribute("aria-labelledby", "as-setup-h");
  box.innerHTML = '<div class="as-setup-card">' +
    '<header class="as-setup-top"><div class="as-prog" role="progressbar" aria-valuemin="1" aria-valuemax="' + STEPS.length + '">' +
    STEPS.map((s) => '<i title="' + esc(s.title) + '"></i>').join("") + "</div>" +
    '<button type="button" class="as-skip" data-skip>Skip</button></header>' +
    '<div class="as-setup-body" data-body></div>' +
    '<footer class="as-setup-foot"><button type="button" class="as-btn is-ghost" data-back>' + ICONS.back + '<span class="visually-hidden">Back</span></button>' +
    '<button type="button" class="as-btn is-pri" data-next></button></footer></div>';
  (document.querySelector(".as") || document.body).append(box);
  const body = box.querySelector("[data-body]");
  const next = box.querySelector("[data-next]");
  const back = box.querySelector("[data-back]");
  const skip = box.querySelector("[data-skip]");
  const name = () => esc(flow.draft.name.trim() || ctx.profile().name);

  function noteFailed(patch) {
    if (patch.avatar) failed.add("avatar");
    const pr = patch.profile;
    if (!pr) return;
    if ("name" in pr) failed.add("name");
    if (pr.setup_done) failed.add("setup_done");
    const s = pr.settings;
    if (!s) return;
    if ("level" in s) failed.add("level");
    if ("involvement" in s) failed.add("involvement");
    if ("quiet" in s) failed.add("quiet");
    if (s.features) failed.add("features");
  }

  function buildRetryPatch(fields) {
    const committed = startFlow(ctx.profile()).saved;
    const out = {};
    if (fields.has("avatar") && !same(flow.draft.avatar, committed.avatar)) out.avatar = flow.draft.avatar;
    const profile = {};
    const draftName = flow.draft.name.trim();
    if (fields.has("name") && draftName && draftName !== committed.name) profile.name = draftName;
    if (fields.has("setup_done") && !ctx.profile().setup_done) profile.setup_done = true;
    const settings = {};
    if (fields.has("level") && flow.draft.settings.level !== committed.settings.level) settings.level = flow.draft.settings.level;
    if (fields.has("involvement") && flow.draft.settings.involvement !== committed.settings.involvement) settings.involvement = flow.draft.settings.involvement;
    if (fields.has("quiet") && !same(flow.draft.settings.quiet, committed.settings.quiet)) settings.quiet = flow.draft.settings.quiet;
    if (fields.has("features")) {
      const features = {};
      for (const [k, v] of Object.entries(flow.draft.settings.features)) {
        if (committed.settings.features[k] !== v) features[k] = v;
      }
      if (Object.keys(features).length) settings.features = features;
    }
    if (Object.keys(settings).length) profile.settings = settings;
    if (Object.keys(profile).length) out.profile = profile;
    return Object.keys(out).length ? out : null;
  }

  function save(patch) {
    if (!patch) return;
    flow = markSaved(flow, patch);
    chain = chain.then(async () => {
      try {
        if (patch.avatar) ctx.setProfile((await ctx.api("/assistant/avatar", { method: "PUT", body: patch.avatar })).profile);
        if (patch.profile) ctx.setProfile((await ctx.api("/assistant/profile", { method: "PATCH", body: patch.profile })).profile);
      } catch (error) {
        noteFailed(patch);
      }
    });
  }

  function avatar(state, uid) {
    return render(flow.draft.avatar, state, { uid });
  }

  const screens = {
    meet: () => '<div class="as-step is-meet"><button type="button" class="as-meet-av" data-shuffle aria-label="Shuffle the look">' + avatar("idle", "su-meet") + "</button>" +
      '<h2 id="as-setup-h" tabindex="-1">Hi, I\u2019m <span data-meet-name>' + name() + "</span>.</h2>" +
      '<p class="as-lede">I keep an eye on your chats and projects, tell you what needs you, and help out within the limits you set.</p>' +
      '<label class="as-namefield"><span>Name</span><input data-name maxlength="40" autocomplete="off" spellcheck="false" value="' + esc(flow.draft.name) + '"></label>' +
      '<button type="button" class="as-btn is-soft" data-shuffle>' + ICONS.dice + "<span>Shuffle my look</span></button></div>",
    look: () => '<div class="as-step is-look"><h2 id="as-setup-h" tabindex="-1">Make ' + name() + " yours</h2>" +
      '<p class="as-lede">Pick a style, an animal and colours. It changes with your chats: thinking, working, waiting on you.</p><div data-picker></div></div>',
    reach: () => '<div class="as-step"><h2 id="as-setup-h" tabindex="-1">How far can ' + name() + " reach?</h2>" +
      '<p class="as-lede">What it may do outside its own thread. Change it any time.</p>' + levelField(flow.draft.settings.level) + "</div>",
    involve: () => '<div class="as-step"><h2 id="as-setup-h" tabindex="-1">When should ' + name() + " come to you?</h2>" +
      '<p class="as-lede">It answers routine questions itself and brings you the rest.</p>' + involvementField(flow.draft.settings.involvement) + quietField(flow.draft.settings.quiet) + "</div>",
    features: () => '<div class="as-step"><h2 id="as-setup-h" tabindex="-1">What should ' + name() + " do?</h2>" +
      '<p class="as-lede">Turn on what helps. Each one has its own switch later.</p>' + featuresField(flow.draft.settings.features) + "</div>",
    done: () => '<div class="as-step is-done"><div class="as-meet-av is-static">' + avatar("done", "su-done") + "</div>" +
      '<h2 id="as-setup-h" tabindex="-1">All set.</h2><p class="as-lede">' + name() + " will brief you here each time you open this page. " +
      "Tap " + name() + " or the menu to change any of this.</p></div>",
  };

  function draw() {
    const id = stepId(flow);
    box.dataset.step = id;
    body.innerHTML = screens[id]();
    box.querySelectorAll(".as-prog i").forEach((dot, i) => dot.classList.toggle("is-on", i <= flow.step));
    const bar = box.querySelector(".as-prog");
    bar.setAttribute("aria-valuenow", String(flow.step + 1));
    bar.setAttribute("aria-valuetext", "Step " + (flow.step + 1) + " of " + STEPS.length + ": " + STEPS[flow.step].title);
    back.hidden = flow.step === 0;
    skip.hidden = isLast(flow);
    next.textContent = id === "meet" ? "Keep " + (flow.draft.name.trim() || ctx.profile().name) : isLast(flow) ? "Open my brief" : "Next";
    if (id === "look") mountPicker(body.querySelector("[data-picker]"), { spec: flow.draft.avatar, onChange: (look) => { flow.draft.avatar = look; } });
    body.scrollTop = 0;
    box.style.setProperty("--progress", String(progress(flow)));
    requestAnimationFrame(() => body.querySelector("#as-setup-h")?.focus({ preventScroll: true }));
  }

  body.addEventListener("input", (e) => {
    if (e.target.matches("[data-name]")) {
      flow.draft.name = e.target.value;
      const label = flow.draft.name.trim() || ctx.profile().name;
      body.querySelector("[data-meet-name]").textContent = label;
      next.textContent = "Keep " + label;
    }
  });
  body.addEventListener("change", (e) => {
    if (e.target.matches("input[type=radio], input[type=checkbox], input[type=time]")) {
      Object.assign(flow.draft.settings, readSettings(body));
    }
  });
  body.addEventListener("click", (e) => {
    if (!e.target.closest("[data-shuffle]")) return;
    flow.draft.avatar = shuffleLook(catalog, flow.draft.avatar);
    const av = body.querySelector(".as-meet-av");
    av.innerHTML = avatar("done", "su-meet");
    av.classList.remove("is-pop");
    void av.offsetWidth;
    av.classList.add("is-pop");
    try { navigator.vibrate && navigator.vibrate(10); } catch (_) {}
    clearTimeout(av.timer);
    av.timer = setTimeout(() => { av.innerHTML = avatar("idle", "su-meet"); }, 1400);
  });
  body.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && e.target.matches("[data-name]")) {
      e.preventDefault();
      next.click();
    }
  });

  let finishing = false;

  async function finish(patch) {
    if (finishing) return;
    finishing = true;
    next.disabled = true;
    back.disabled = true;
    skip.disabled = true;
    save(patch);
    await chain;
    if (failed.size) {
      // One more try for what did not save on the way, using the current draft.
      const again = buildRetryPatch(new Set(failed));
      failed.clear();
      if (again) {
        save(again);
        await chain;
      }
    }
    if (failed.size) ctx.toast("Could not save your setup. It will ask again next time.");
    box.classList.add("is-leaving");
    setTimeout(() => box.remove(), matchMedia("(prefers-reduced-motion: reduce)").matches ? 0 : 280);
  }

  next.addEventListener("click", () => {
    if (finishing) return;
    const id = stepId(flow);
    if (id === "meet" && !flow.draft.name.trim()) flow.draft.name = ctx.profile().name;
    if (isLast(flow)) return finish(stepPatch("done", flow.draft, flow.saved));
    save(stepPatch(id, flow.draft, flow.saved));
    flow = go(flow, 1);
    draw();
  });
  back.addEventListener("click", () => {
    if (finishing) return;
    flow = go(flow, -1);
    draw();
  });
  skip.addEventListener("click", () => finish({ profile: { setup_done: true } }));

  draw();
}
