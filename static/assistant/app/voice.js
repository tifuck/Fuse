import { mountDictation } from "../../chat/dictation-session.js";

function openVoiceScreen(renderAvatar, cancel, finish) {
  const screen = document.createElement("dialog");
  screen.className = "voice-screen";
  screen.setAttribute("aria-label", "Dictation");
  screen.innerHTML = `
    <div class="voice-status" role="status">Starting microphone…</div>
    <div class="voice-avatar" aria-hidden="true">${renderAvatar()}</div>
    <div class="voice-words" dir="auto" aria-live="polite"></div>
    <div class="voice-actions">
      <button type="button" data-dictation-cancel>Cancel</button>
      <button type="button" data-dictation-done autofocus>Review</button>
    </div>`;
  // A touch starting on the mic can release over Review once the modal
  // appears. Only accept pointer clicks that began inside the modal.
  let pressed = false;
  screen.addEventListener("pointerdown", () => { pressed = true; });
  screen.addEventListener("click", event => {
    if (event.detail && !pressed) event.stopPropagation();
  }, true);
  const review = screen.querySelector("[data-dictation-done]");
  review.addEventListener("click", finish);
  screen.querySelector("[data-dictation-cancel]").addEventListener("click", cancel);
  screen.addEventListener("cancel", event => { event.preventDefault(); cancel(); });
  document.body.append(screen);
  screen.showModal();
  return {
    review,
    status: screen.querySelector(".voice-status"),
    avatar: screen.querySelector(".voice-avatar"),
    words: screen.querySelector(".voice-words"),
    close() { screen.close(); screen.remove(); },
  };
}

export function mountAssistantVoice({ input, form, config, renderAvatar }) {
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
    openScreen: (cancel, finish) => openVoiceScreen(renderAvatar, cancel, finish),
    notify(message) {
      hint(message);
      timer = setTimeout(() => hint(""), 6000);
    },
  });
}
