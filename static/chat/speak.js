// Read aloud: a finished reply spoken by the site's text-to-speech server
// (/speech/speak, app/tts.py), which cleans code and paths out first. Only
// created when the admin's Test passed (S.config.tts); every view's button
// calls toggle(button, markdown).
function csrfToken() {
  const el = document.querySelector('meta[name="csrf-token"]');
  return (el && el.getAttribute("content")) || "";
}

// Console and Tail's foot button, Desktop's reply action.
const BUTTONS = '[data-speak], [data-theme-turn-act="speak"]';

export function createSpeak({ picker }) {
  let current = null;

  // A reading belongs to its reply, not to the button that started it: a
  // repaint, or a return to the chat, draws a new button for the same reply.
  const keyOf = (btn) => btn.closest("article")?._message?.id || btn;
  const buttonOf = (run) => (run.btn.isConnected || run.key === run.btn ? run.btn
    : [...document.querySelectorAll("article")].find((el) => el._message?.id === run.key)?.querySelector(BUTTONS) || run.btn);

  function stop() {
    const run = current;
    current = null;
    if (!run) return;
    run.abort.abort();
    if (run.audio) {
      run.audio.onended = run.audio.onerror = null;
      run.audio.pause();
    }
    if (run.url) URL.revokeObjectURL(run.url);
    const btn = buttonOf(run);
    btn.setAttribute("aria-pressed", "false");
    btn.classList.remove("is-loading");
  }

  // Whether this reply is being read: a button drawn for it shows it pressed.
  const playing = (id) => Boolean(current && id && current.key === id);

  async function toggle(btn, text) {
    const key = keyOf(btn);
    const again = current && current.key === key;
    if (again) current.btn = btn;
    stop();
    if (again || !String(text || "").trim()) return;
    const run = current = { key, btn, abort: new AbortController(), audio: null, url: "" };
    btn.setAttribute("aria-pressed", "true");
    btn.classList.add("is-loading");
    try {
      const r = await fetch("/speech/speak", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken() },
        body: JSON.stringify({ text }),
        signal: run.abort.signal,
      });
      if (!r.ok) {
        const data = await r.json().catch(() => ({}));
        throw new Error((data.error && data.error.message) || `Read aloud failed (${r.status}).`);
      }
      const blob = await r.blob();
      if (current !== run) return;
      run.url = URL.createObjectURL(blob);
      run.audio = new Audio(run.url);
      run.audio.onended = () => { if (current === run) stop(); };
      run.audio.onerror = () => {
        if (current !== run) return;
        stop();
        picker.setHint("Read aloud failed.", true);
      };
      buttonOf(run).classList.remove("is-loading");
      await run.audio.play();
    } catch (err) {
      if (run.abort.signal.aborted) return;
      if (current === run) stop();
      picker.setHint(err.message || "Read aloud failed.", true);
    }
  }

  return { toggle, stop, playing };
}
