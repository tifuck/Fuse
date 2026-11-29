// Read aloud: a finished reply spoken by the site's text-to-speech server
// (/speech/speak, app/tts.py), which cleans code and paths out first. Only
// created when the admin's Test passed (S.config.tts); every view's button
// calls toggle(button, markdown).
function csrfToken() {
  const el = document.querySelector('meta[name="csrf-token"]');
  return (el && el.getAttribute("content")) || "";
}

export function createSpeak({ picker }) {
  let current = null;

  function stop() {
    const run = current;
    current = null;
    if (!run) return;
    run.abort.abort();
    if (run.audio) run.audio.pause();
    if (run.url) URL.revokeObjectURL(run.url);
    run.btn.setAttribute("aria-pressed", "false");
    run.btn.classList.remove("is-loading");
  }

  async function toggle(btn, text) {
    const again = current && current.btn === btn;
    stop();
    if (again || !String(text || "").trim()) return;
    const run = current = { btn, abort: new AbortController(), audio: null, url: "" };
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
      run.audio.onended = run.audio.onerror = () => { if (current === run) stop(); };
      btn.classList.remove("is-loading");
      await run.audio.play();
    } catch (err) {
      if (run.abort.signal.aborted) return;
      if (current === run) stop();
      picker.setHint(err.message || "Read aloud failed.", true);
    }
  }

  return { toggle, stop };
}
