// Dictation: the composer's mic. Speech streams into the message box as it
// is recognised (the open phrase is re-decoded about once a second, each
// phrase once more when it ends), under a small live overlay.
import { Phrases, splice, wav } from './dictation-core.js';

const BANDS = 14;
const HOLD_MS = 400;
const MAX_MS = 5 * 60 * 1000;
const MAC = /Mac|iP(hone|ad|od)/.test(navigator.platform || navigator.userAgent);
export const HOTKEY_LABEL = MAC ? "⌘⇧Space" : "Ctrl+Shift+Space";

function csrfToken() {
  const el = document.querySelector('meta[name="csrf-token"]');
  return (el && el.getAttribute("content")) || "";
}

function micError(err) {
  const name = err && err.name;
  if (name === "NotAllowedError" || name === "SecurityError") return "Microphone access is blocked. Allow it in the browser's site settings.";
  if (name === "NotFoundError" || name === "OverconstrainedError") return "No microphone found.";
  if (name === "NotReadableError") return "The microphone is in use by another app.";
  return "Could not start the microphone.";
}

function clock(ms) {
  const s = Math.floor(ms / 1000);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
}

export function mountDictation({ button, input, form, box, anchor, markup, draft, notify, hint }) {
  const overlay = document.createElement("div");
  overlay.className = "dictation";
  overlay.hidden = true;
  overlay.setAttribute("role", "group");
  overlay.setAttribute("aria-label", "Dictation");
  overlay.append(markup.content.cloneNode(true));
  overlay.querySelector(".dictation-bars").innerHTML = Array.from({ length: BANDS * 2 }, (_, i) => `<i style="--i:${i}"></i>`).join("");
  const review = overlay.querySelector("[data-dictation-done]");
  review.title = `Review (Enter or ${HOTKEY_LABEL})`;
  review.setAttribute("aria-label", "Review dictation");
  for (const node of review.childNodes) {
    if (node.nodeType === Node.TEXT_NODE) node.textContent = node.textContent.replace(/done/i, "Review");
  }
  anchor.before(overlay);
  const bars = [...overlay.querySelectorAll(".dictation-bars i")];
  const timeEl = overlay.querySelector("[data-dictation-time]");

  // A modal stays above the dock and makes the rest of the page inert. Keep
  // the draft live behind it, just as it is under the desktop meter.
  const screen = document.createElement("dialog");
  screen.className = "voice-screen";
  screen.setAttribute("aria-label", "Dictation");
  screen.innerHTML = `
    <div class="voice-status" role="status"></div>
    <div class="voice-orb" aria-hidden="true"></div>
    <div class="voice-words" dir="auto" aria-live="polite"></div>
    <div class="voice-actions">
      <button type="button" data-dictation-cancel>Cancel</button>
      <button type="button" data-dictation-done autofocus>Review</button>
    </div>`;
  document.body.append(screen);
  const status = screen.querySelector(".voice-status");
  const orb = screen.querySelector(".voice-orb");
  const words = screen.querySelector(".voice-words");
  const mobileReview = screen.querySelector("[data-dictation-done]");
  let run = null;

  // Text goes to the chat dictation started in: the box while it is on
  // screen, its saved draft while another chat is.
  function here(r = run) {
    if (!draft) return true;
    r.key = draft.currentDraftKey(r.key);
    return draft.draftKey() === r.key;
  }
  function boxText() { return here() ? input.value : draft.drafts.get(run.key) || ""; }

  function write(text) {
    if (!run || run.detached) return;
    if (boxText() !== run.written) { detach(); return; }
    if (screen.open && words.textContent !== text) {
      words.textContent = text;
      words.scrollTop = words.scrollHeight;
    }
    // A silent recording must not delete a selection.
    const { value, caret } = text ? splice(run.before, text, run.after) : { value: run.original, caret: run.before.length };
    if (value === run.written) return;
    run.written = value;
    if (!here()) { draft.drafts.set(run.key, value); return; }
    run.writing = true;
    input.value = value;
    input.setSelectionRange(caret, caret);
    input.dispatchEvent(new Event("input", { bubbles: true }));
    run.writing = false;
  }

  async function decode(p) {
    const samples = p.samples;
    const r = await fetch("/speech/transcribe", {
      method: "POST",
      headers: { "Content-Type": "audio/wav", "X-CSRF-Token": csrfToken() },
      body: wav(p.chunks.slice()),
      signal: run.abort.signal,
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) {
      const err = new Error((data.error && data.error.message) || `Dictation failed (${r.status}).`);
      // The server refused this audio: a retry decodes it no better.
      err.permanent = r.status >= 400 && r.status < 500 && r.status !== 408 && r.status !== 429;
      throw err;
    }
    p.text = String(data.text || "").trim();
    p.sent = samples;
  }

  // One request at a time, finished phrases first; GPU decodes take ~0.3 s.
  // A failed decode is retried with a growing backoff; three in a row show
  // the error, which clears itself on the next good decode. A phrase is given
  // up (its words lost) only once dictation is stopping or the server refused
  // its audio: dropping it on a short outage lost what was said.
  async function pump() {
    if (!run || run.busy) return;
    const p = run.phrases.next(run.stopping ? 0 : 500);
    if (!p) { if (run.stopping && run.phrases.settled()) settle(); return; }
    run.busy = true;
    const current = run;
    try {
      await decode(p);
      if (run !== current) return;
      current.failures = 0;
      hint("");
      if (screen.open && !current.stopping) status.textContent = "Listening";
    } catch (err) {
      if (current.abort.signal.aborted) return;
      current.failures += 1;
      if (current.failures >= 3) {
        const message = err.message || "Dictation failed.";
        hint(message);
        if (screen.open) status.textContent = message;
        if (current.stopping || err.permanent) current.error = message;
      }
      if (current.failures >= 3 && (current.stopping || err.permanent)) {
        p.sent = p.samples;
        current.failures = 0;
      } else {
        await new Promise(done => setTimeout(done, Math.min(300 * 2 ** (current.failures - 1), 5000)));
      }
    } finally {
      current.busy = false;
    }
    if (run !== current) return;
    write(current.phrases.text());
    pump();
  }

  function frame() {
    if (!run || !run.analyser) return;
    // Sending and slash commands set the box without an input event.
    if (boxText() !== run.written) { detach(); return; }
    const data = run.freq;
    const half = BANDS;
    // Height is loudness (-55 dB silent, -15 dB full); the spectrum only
    // shapes it, so the bars follow the voice at any mic gain.
    run.analyser.getFloatTimeDomainData(run.wave);
    let sq = 0;
    for (let i = 0; i < run.wave.length; i++) sq += run.wave[i] * run.wave[i];
    const db = 20 * Math.log10(Math.sqrt(sq / run.wave.length) + 1e-8);
    const loud = Math.min(1, Math.max(0, (db + 55) / 40));
    const elapsed = performance.now() - run.started;
    if (elapsed >= MAX_MS) { finish(); return; }
    run.raf = requestAnimationFrame(frame);
    if (screen.open) {
      orb.style.setProperty("--voice-level", loud.toFixed(3));
      return;
    }
    run.analyser.getByteFrequencyData(data);
    const shape = [];
    for (let i = 0; i < half; i++) {
      // Log-spaced voice bands, 150 Hz to ~5 kHz, mirrored around the middle.
      const lo = Math.floor(run.binLo * Math.pow(run.binHi / run.binLo, i / half));
      const hi = Math.max(lo + 1, Math.floor(run.binLo * Math.pow(run.binHi / run.binLo, (i + 1) / half)));
      let sum = 0;
      for (let b = lo; b < hi; b++) sum += data[b];
      shape.push(sum / (hi - lo));
    }
    const top = Math.max(1, ...shape);
    for (let i = 0; i < half; i++) {
      const v = loud * (0.35 + 0.65 * shape[i] / top);
      const prev = run.levels[i];
      run.levels[i] = v > prev ? prev + (v - prev) * 0.6 : prev + (v - prev) * 0.2;
    }
    overlay.classList.toggle("is-voiced", loud > 0.25);
    for (let i = 0; i < half; i++) {
      const edge = 1 - 0.55 * Math.pow(i / half, 1.6);
      const h = Math.max(0.1, run.levels[i] * edge);
      bars[half - 1 - i].style.transform = `scaleY(${h.toFixed(3)})`;
      bars[half + i].style.transform = `scaleY(${h.toFixed(3)})`;
    }
    timeEl.textContent = clock(elapsed);
  }

  function showOverlay(on) {
    if (on && matchMedia("(max-width: 800px)").matches) {
      input.blur();
      status.textContent = "Starting microphone…";
      words.textContent = "";
      orb.style.setProperty("--voice-level", 0);
      screenPressed = false;
      screen.showModal();
    } else if (!on && screen.open) {
      screen.close();
      words.textContent = "";
    }
    overlay.hidden = !on || screen.open;
    review.disabled = mobileReview.disabled = false;
    button.classList.toggle("is-live", on);
    button.setAttribute("aria-pressed", on ? "true" : "false");
    box.classList.toggle("is-dictating", on);
  }

  function release(r) {
    cancelAnimationFrame(r.raf);
    if (r.stream) r.stream.getTracks().forEach(t => t.stop());
    if (r.ctx) r.ctx.close().catch(() => {});
    r.stream = r.ctx = r.analyser = null;
  }

  async function start() {
    if (run || input.disabled || input.readOnly || !button.getClientRects().length) return;
    if (!navigator.mediaDevices || !window.AudioWorkletNode) {
      notify("Dictation needs a browser with microphone access over HTTPS.");
      return;
    }
    window.fuseSound?.play("micOn");
    const value = input.value;
    const from = input.selectionStart ?? value.length;
    const to = input.selectionEnd ?? value.length;
    const r = run = {
      key: draft?.draftKey(), original: value, before: value.slice(0, from), after: value.slice(to), written: value,
      phrases: new Phrases(), abort: new AbortController(), busy: false, failures: 0,
      stopping: false, detached: false, started: performance.now(), levels: new Array(BANDS).fill(0),
    };
    overlay.classList.remove("is-finishing", "is-voiced");
    overlay.classList.add("is-starting");
    bars.forEach(b => { b.style.transform = "scaleY(0.1)"; });
    timeEl.textContent = "0:00";
    showOverlay(true);
    if (!screen.open && matchMedia("(pointer: fine)").matches) input.focus({ preventScroll: true });
    try {
      r.stream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      if (run !== r) { release(r); return; }
      r.ctx = new AudioContext();
      await r.ctx.audioWorklet.addModule(new URL("./dictation-worklet.js", import.meta.url));
      if (run !== r) { release(r); return; }
      const source = r.ctx.createMediaStreamSource(r.stream);
      r.analyser = r.ctx.createAnalyser();
      r.analyser.fftSize = 1024;
      r.analyser.minDecibels = -88;
      r.analyser.maxDecibels = -28;
      r.analyser.smoothingTimeConstant = 0.55;
      r.freq = new Uint8Array(r.analyser.frequencyBinCount);
      r.wave = new Float32Array(r.analyser.fftSize);
      const hz = r.ctx.sampleRate / r.analyser.fftSize;
      r.binLo = Math.max(1, Math.round(150 / hz));
      r.binHi = Math.min(r.analyser.frequencyBinCount - 1, Math.round(5000 / hz));
      const capture = new AudioWorkletNode(r.ctx, "dictation-capture");
      capture.port.onmessage = (event) => {
        if (run !== r || r.stopping) return;
        r.phrases.push(event.data);
        pump();
      };
      source.connect(r.analyser);
      source.connect(capture);
      capture.connect(r.ctx.destination);
      if (r.ctx.state === "suspended") await r.ctx.resume();
      if (run !== r) { release(r); return; }
      r.live = true;
    } catch (err) {
      if (run !== r) return;
      release(r);
      run = null;
      showOverlay(false);
      overlay.classList.remove("is-starting");
      notify(micError(err));
      return;
    }
    r.started = performance.now();
    if (screen.open) status.textContent = "Listening";
    overlay.classList.remove("is-starting");
    r.raf = requestAnimationFrame(frame);
  }

  function end() {
    const r = run;
    run = null;
    if (!r) return;
    r.abort.abort();
    release(r);
    hint("");
    showOverlay(false);
  }

  // Stop listening and let the last phrases finish decoding into the box.
  function finish() {
    if (!run || run.stopping) return;
    // Still waiting on the mic (permission prompt): nothing was heard yet.
    if (!run.live) { cancel(); return; }
    window.fuseSound?.play("micOff");
    run.stopping = true;
    release(run);
    run.phrases.close();
    review.disabled = mobileReview.disabled = true;
    if (screen.open) {
      status.textContent = "Finishing…";
      orb.style.setProperty("--voice-level", 0);
    }
    overlay.classList.add("is-finishing");
    overlay.classList.remove("is-voiced");
    pump();
  }

  function settle() {
    const r = run;
    write(r.phrases.text());
    end();
    if (r.error) notify(r.error);
    if (!r.detached && here(r) && matchMedia("(pointer: fine)").matches) input.focus({ preventScroll: true });
  }

  function cancel() {
    const r = run;
    if (!r) return;
    window.fuseSound?.play("micOff");
    const restore = !r.detached && boxText() === r.written && r.written !== r.original;
    end();
    if (!restore) return;
    if (!here(r)) { draft.drafts.set(r.key, r.original); return; }
    input.value = r.original;
    input.dispatchEvent(new Event("input", { bubbles: true }));
  }

  // The box changed under us (typing, another chat): keep it, stop dictating.
  function detach() {
    if (!run) return;
    run.detached = true;
    end();
  }

  function toggle() { if (run) finish(); else start(); }

  let pressedAt = 0, touchStart = 0;
  button.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    event.preventDefault();
    try { button.setPointerCapture?.(event.pointerId); } catch (_) {}
    pressedAt = run ? 0 : performance.now();
    // A tap activates audio on pointerup, not pointerdown. A long press
    // still starts while held so releasing it can finish dictation.
    if (event.pointerType === 'touch' && !run) {
      touchStart = setTimeout(() => { touchStart = 0; start(); }, HOLD_MS);
    } else toggle();
  });
  const releasePress = (event) => {
    if (touchStart) {
      clearTimeout(touchStart);
      touchStart = 0;
      if (event.type === 'pointerup') start();
    } else if (pressedAt && run && performance.now() - pressedAt > HOLD_MS) finish();
    pressedAt = 0;
  };
  button.addEventListener("pointerup", releasePress);
  button.addEventListener("pointercancel", releasePress);
  button.addEventListener("click", (event) => { if (event.detail === 0) toggle(); });
  // A touch starting on the mic can release over Review once the modal
  // appears. Only accept pointer clicks that began inside the modal.
  let screenPressed = false;
  screen.addEventListener("pointerdown", () => { screenPressed = true; });
  screen.addEventListener("click", event => {
    if (event.detail && !screenPressed) event.stopPropagation();
  }, true);
  for (const surface of [overlay, screen]) {
    surface.querySelector("[data-dictation-cancel]").addEventListener("click", cancel);
    surface.querySelector("[data-dictation-done]").addEventListener("click", finish);
  }
  screen.addEventListener("cancel", event => { event.preventDefault(); cancel(); });
  window.addEventListener("pagehide", detach);
  button.title = `Dictate (${HOTKEY_LABEL})`;

  // Typing or sending in another chat leaves the dictated one alone.
  input.addEventListener("input", () => { if (run && !run.writing && here()) detach(); });
  // The send button: what is in the box goes; stop before more text lands in it.
  form.addEventListener("submit", () => { if (run && here()) detach(); }, true);

  let hotkeyAt = 0;
  document.addEventListener("keydown", (event) => {
    // A terminal's keys are the shell's.
    if (event.target instanceof Element && event.target.closest("[data-terminal]")) return;
    const hotkey = event.code === "Space" && event.shiftKey && (MAC ? event.metaKey : event.ctrlKey) && !event.altKey;
    if (hotkey) {
      event.preventDefault();
      event.stopImmediatePropagation();
      if (event.repeat) return;
      hotkeyAt = run ? 0 : performance.now();
      toggle();
      return;
    }
    if (!run || event.isComposing || !here()) return;
    // Escape in an open menu closes that menu, not dictation.
    if (event.key === "Escape" && !(event.target instanceof Element && event.target.closest('[role="dialog"], [role="menu"]'))) {
      event.preventDefault();
      event.stopImmediatePropagation();
      cancel();
    } else if (event.key === "Enter" && !event.shiftKey && (event.target === input || event.target === document.body)) {
      event.preventDefault();
      event.stopImmediatePropagation();
      finish();
    }
  }, true);
  document.addEventListener("keyup", (event) => {
    // Held past HOLD_MS, the hotkey is push-to-talk: letting go finishes.
    if (!hotkeyAt || !["Space", "ShiftLeft", "ShiftRight", "ControlLeft", "ControlRight", "MetaLeft", "MetaRight"].includes(event.code)) return;
    if (run && performance.now() - hotkeyAt > HOLD_MS) finish();
    hotkeyAt = 0;
  }, true);

  return { start, finish, cancel, get active() { return Boolean(run); } };
}
