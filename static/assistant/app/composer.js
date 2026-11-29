// The composer: a growing text box, the round button (send, hold to talk,
// or stop the assistant's reply) and the suggestion chips above it.
import { buzz } from "./controls.js";
import { api } from "./net.js";
import { esc } from "./md.js";
import { ICONS } from "./cards.js";

const DRAFT = "fuse.assistant.draft.v1";

// Whether speech to text is on: the page config says so when it knows;
// else one empty POST asks (404 when off, 400 for the empty body when on).
// shortcut: the probe goes once the page config carries "speech".
async function speechOn(config) {
  if (typeof config.speech === "boolean") return config.speech;
  const hit = sessionStorage.getItem("fuse.assistant.speech");
  if (hit) return hit === "1";
  if (!navigator.mediaDevices || !window.AudioWorkletNode) return false;
  try {
    await api("/speech/transcribe", { method: "POST", raw: new Blob([], { type: "audio/wav" }) });
    return true;
  } catch (error) {
    const on = error.status === 400 || error.status === 429;
    if (error.status) sessionStorage.setItem("fuse.assistant.speech", on ? "1" : "0");
    return on;
  }
}

export function createComposer({ form, input, go, sugg, config, onSend, onStop, isRunning, toast, placeholder }) {
  let speech = false;
  let rec = null;
  let held = 0;
  let x0 = 0;
  let cancelled = false;
  let chipsHtml = "";

  speechOn(config).then((on) => {
    speech = on;
    sync();
  });

  const text = () => input.value.trim();
  function grow() {
    input.style.height = "auto";
    if (!input.value) return;
    input.style.height = Math.min(input.scrollHeight, 168) + "px";
  }
  function sync() {
    const mode = text() ? "send" : isRunning() ? "stop" : speech ? "mic" : "send";
    go.dataset.mode = mode;
    go.disabled = mode === "send" && !text();
    go.innerHTML = mode === "stop" ? ICONS.stop : mode === "mic" ? ICONS.mic : ICONS.send;
    go.setAttribute("aria-label", mode === "stop" ? "Stop the reply" : mode === "mic" ? "Hold to talk" : "Send");
    form.classList.toggle("has-text", Boolean(text()));
    try {
      if (input.value) sessionStorage.setItem(DRAFT, input.value);
      else sessionStorage.removeItem(DRAFT);
    } catch (_) {}
  }
  function submit() {
    const value = text();
    if (!value) return;
    onSend(value);
  }

  input.value = sessionStorage.getItem(DRAFT) || "";
  input.addEventListener("input", () => {
    grow();
    sync();
  });
  input.addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey && !e.isComposing && !matchMedia("(pointer: coarse)").matches) {
      e.preventDefault();
      submit();
    }
  });
  form.addEventListener("submit", (e) => {
    e.preventDefault();
    if (go.dataset.mode === "send") submit();
  });

  async function startTalk() {
    held = performance.now();
    cancelled = false;
    go.classList.add("is-listening");
    form.classList.add("is-listening");
    input.placeholder = "Listening\u2026 let go to send";
    buzz(12);
    try {
      const voice = await import("./voice.js");
      if (!go.classList.contains("is-listening")) return;
      rec = await voice.record({
        onLevel: (v) => go.style.setProperty("--level", v.toFixed(2)),
        onLimit: () => endTalk(),
      });
      rec.voice = voice;
      if (!go.classList.contains("is-listening")) {
        rec.cancel();
        rec = null;
      }
    } catch (_) {
      stopUi();
      toast("The microphone is not available.");
    }
  }
  function stopUi() {
    go.classList.remove("is-listening");
    form.classList.remove("is-listening");
    go.style.removeProperty("--level");
    input.placeholder = placeholder();
  }
  async function endTalk() {
    if (!go.classList.contains("is-listening")) return;
    const short = performance.now() - held < 350;
    stopUi();
    const r = rec;
    rec = null;
    if (!r || short || cancelled) {
      if (r) r.cancel();
      if (short) toast("Hold to talk");
      return;
    }
    const buf = await r.stop();
    if (!buf) return toast("I did not hear anything.");
    go.classList.add("is-busy");
    try {
      const said = await r.voice.transcribe(buf, api);
      if (said) onSend(said);
      else toast("I did not catch that.");
    } catch (error) {
      toast(error.message || "Could not transcribe that.");
    } finally {
      go.classList.remove("is-busy");
    }
  }

  go.addEventListener("pointerdown", (e) => {
    if (go.dataset.mode !== "mic" || e.button > 0) return;
    e.preventDefault();
    x0 = e.clientX;
    try { go.setPointerCapture(e.pointerId); } catch (_) {}
    startTalk();
  });
  go.addEventListener("pointermove", (e) => {
    if (!go.classList.contains("is-listening")) return;
    const away = x0 - e.clientX > 80;
    if (away !== cancelled) {
      cancelled = away;
      input.placeholder = away ? "Let go to cancel" : "Listening\u2026 let go to send";
      if (away) buzz(6);
    }
  });
  go.addEventListener("pointerup", endTalk);
  go.addEventListener("pointercancel", () => {
    cancelled = true;
    endTalk();
  });
  go.addEventListener("keydown", (e) => {
    if (go.dataset.mode === "mic" && (e.key === " " || e.key === "Enter") && !e.repeat) {
      e.preventDefault();
      startTalk();
    }
  });
  go.addEventListener("keyup", (e) => {
    if (go.dataset.mode === "mic" && (e.key === " " || e.key === "Enter")) endTalk();
  });
  go.addEventListener("click", (e) => {
    if (go.dataset.mode === "stop") {
      e.preventDefault();
      onStop();
    } else if (go.dataset.mode === "mic") e.preventDefault();
  });

  sugg.addEventListener("click", (e) => {
    const chip = e.target.closest("[data-say]");
    if (!chip) return;
    buzz(6);
    const say = chip.dataset.say;
    if (say.endsWith("\u2026")) {
      input.value = say.slice(0, -1).trimEnd() + " ";
      grow();
      sync();
      input.focus();
      input.setSelectionRange(input.value.length, input.value.length);
    } else onSend(say);
  });

  grow();
  sync();
  return {
    sync,
    clear() {
      input.value = "";
      grow();
      sync();
    },
    focus(prefill) {
      if (prefill != null) input.value = prefill;
      grow();
      sync();
      input.focus();
    },
    chips(list) {
      const html = list.map((s) => '<button type="button" class="as-chip" data-say="' + esc(s) + '">' + esc(s) + "</button>").join("");
      if (chipsHtml !== html) sugg.innerHTML = chipsHtml = html;
    },
    setPlaceholder() {
      if (!go.classList.contains("is-listening")) input.placeholder = placeholder();
    },
  };
}
