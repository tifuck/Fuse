import { mountDictation } from "../../chat/dictation-session.js";

export function mountAssistantVoice({ input, form, config }) {
  if (!config) return null;
  form.classList.add("as-voice");
  const button = document.createElement("button");
  button.type = "button";
  button.className = "as-voice-mic";
  button.setAttribute("aria-label", "Dictate");
  button.setAttribute("aria-pressed", "false");
  button.innerHTML = `<svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true">
    <rect x="9" y="2" width="6" height="13" rx="3"/><path d="M5 11v1a7 7 0 0 0 14 0v-1M12 19v3"/></svg>`;
  const submit = form.querySelector('button[type="submit"],button:not([type])');
  if (submit) submit.before(button);
  else form.append(button);

  const markup = document.createElement("template");
  markup.innerHTML = `
    <button type="button" data-dictation-cancel title="Cancel (Esc)">Cancel</button>
    <span class="dictation-bars" aria-hidden="true"></span>
    <span data-dictation-time></span>
    <button type="button" data-dictation-done>Review</button>`;
  const error = document.createElement("div");
  error.className = "as-voice-error";
  error.setAttribute("role", "alert");
  form.append(error);
  let timer;
  function hint(message) {
    clearTimeout(timer);
    error.textContent = message;
  }
  return mountDictation({
    input, form, box: form, button, anchor: error, markup, hint,
    notify(message) {
      hint(message);
      timer = setTimeout(() => hint(""), 6000);
    },
  });
}
