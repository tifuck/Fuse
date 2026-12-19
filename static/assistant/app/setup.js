// First run or Settings > Run setup again. Keep a draft until the user
// confirms, so reviewing permissions and going back never grants access.
import { render } from "../avatar/render.js";
import { finishPatch, go, isLast, startFlow, stepId } from "./setup-flow.js";
import { mountPicker } from "./picker.js";
import { featuresField, involvementField, levelField, quietField, readSettings } from "./forms.js";
import { esc } from "./md.js";
import { ICONS } from "./cards.js";

export function runSetup(ctx) {
  if (document.querySelector(".as-setup")) return;
  let flow = startFlow(ctx.profile());
  const { draft } = flow;
  const box = document.createElement("dialog");
  box.className = "as-setup as-welcome";
  box.setAttribute("aria-labelledby", "as-setup-h");
  box.innerHTML = '<div class="as-setup-card">' +
    '<header class="as-setup-top"><h2 id="as-setup-h" tabindex="-1"></h2>' +
    '<button type="button" class="as-skip" data-skip>Skip setup</button></header>' +
    '<div class="as-setup-body" data-body></div>' +
    '<div role="alert" data-error hidden></div>' +
    '<footer class="as-setup-foot"><button type="button" class="as-btn is-ghost" data-review></button>' +
    '<button type="button" class="as-btn is-pri" data-next>Get started</button></footer></div>';
  (document.querySelector(".as") || document.body).append(box);
  const body = box.querySelector("[data-body]");
  const title = box.querySelector("h2");
  const review = box.querySelector("[data-review]");
  const error = box.querySelector("[data-error]");

  function draw() {
    const settings = draft.settings;
    box.dataset.step = stepId(flow);
    if (!isLast(flow)) {
      title.textContent = "Meet your assistant";
      review.textContent = "Preferences";
      body.innerHTML = '<div class="as-step"><p class="as-lede">Pick a companion to help you keep up with your chats. You can change everything later in Settings.</p>' +
        '<label class="as-namefield"><span>Name</span><input data-name maxlength="40" autocomplete="off" spellcheck="false" placeholder="' + esc(flow.saved.name) + '" value="' + esc(draft.name) + '"></label>' +
        '<div data-picker></div></div>';
      mountPicker(body.querySelector("[data-picker]"), { spec: draft.avatar, onChange: (look) => { draft.avatar = look; } });
    } else {
      title.textContent = "Preferences";
      review.innerHTML = ICONS.back + " Back";
      body.innerHTML = '<div class="as-step"><div class="as-welcome-id">' + render(draft.avatar, "idle") +
        '<p class="as-lede">Choose what ' + esc(draft.name.trim() || flow.saved.name) + ' can do outside this conversation.</p></div>' +
        levelField(settings.level) +
        '<details><summary>Notifications and quiet hours</summary>' + involvementField(settings.involvement) + quietField(settings.quiet) + '</details>' +
        '<details><summary>Features</summary>' + featuresField(settings.features) + '</details></div>';
    }
    body.scrollTop = 0;
    title.focus({ preventScroll: true });
  }

  body.addEventListener("input", (e) => {
    if (e.target.matches("[data-name]")) draft.name = e.target.value;
  });
  body.addEventListener("change", (e) => {
    if (!isLast(flow)) return;
    const key = e.target.name;
    if (key.startsWith("f-")) draft.settings.features[key.slice(2)] = e.target.checked;
    else if (key.startsWith("quiet")) Object.assign(draft.settings, readSettings(body.querySelector(".as-quietbox")));
    else if (key === "level" || key === "involvement") draft.settings[key] = e.target.value;
  });
  review.addEventListener("click", () => {
    flow = go(flow, isLast(flow) ? -1 : 1);
    draw();
  });

  async function finish(skip) {
    if (box.inert) return;
    const patch = skip ? { profile: { setup_done: true } } : finishPatch(flow);
    box.inert = true;
    error.hidden = true;
    try {
      if (patch.avatar) {
        const { profile } = await ctx.api("/assistant/avatar", { method: "PUT", body: patch.avatar });
        flow.saved.avatar = profile.avatar;
        ctx.setProfile(profile);
      }
      const { profile } = await ctx.api("/assistant/profile", { method: "PATCH", body: patch.profile });
      ctx.setProfile(profile);
      box.close();
      box.remove();
    } catch (_) {
      box.inert = false;
      error.textContent = "Couldn’t finish setup. Check your connection and try again.";
      error.hidden = false;
      box.querySelector("[data-next]").focus();
    }
  }

  box.addEventListener("cancel", (e) => { e.preventDefault(); finish(true); });
  box.querySelector("[data-skip]").addEventListener("click", () => finish(true));
  box.querySelector("[data-next]").addEventListener("click", () => finish(false));
  body.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.isComposing && e.target.matches("[data-name]")) finish(false);
  });
  box.showModal();
  draw();
}
