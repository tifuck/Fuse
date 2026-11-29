// Hold to talk: record while the mic is held, then transcribe the phrase
// through /speech/transcribe (app/web/speech.py). Loaded on the first hold.
import { wav, RATE } from "../../chat/dictation-core.js";

const MAX_MS = 28000;

export async function record({ onLevel, onLimit } = {}) {
  const stream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true } });
  const ctx = new AudioContext();
  try {
    await ctx.audioWorklet.addModule(new URL("../../chat/dictation-worklet.js", import.meta.url));
  } catch (error) {
    stream.getTracks().forEach((t) => t.stop());
    await ctx.close();
    throw error;
  }
  const src = ctx.createMediaStreamSource(stream);
  const node = new AudioWorkletNode(ctx, "dictation-capture");
  const chunks = [];
  let samples = 0;
  node.port.onmessage = (e) => {
    chunks.push(e.data);
    samples += e.data.length;
    if (onLevel) {
      let sum = 0;
      for (let i = 0; i < e.data.length; i++) sum += e.data[i] * e.data[i];
      onLevel(Math.min(1, Math.sqrt(sum / e.data.length) / 6000));
    }
    if (samples >= (MAX_MS / 1000) * RATE && onLimit) onLimit();
  };
  src.connect(node);
  let closed = false;
  const close = async () => {
    if (closed) return;
    closed = true;
    src.disconnect();
    node.disconnect();
    stream.getTracks().forEach((t) => t.stop());
    await ctx.close().catch(() => {});
  };
  return {
    async stop() {
      await close();
      return samples > RATE * 0.3 ? wav(chunks) : null;
    },
    cancel: close,
  };
}

export async function transcribe(buf, api) {
  const data = await api("/speech/transcribe", { method: "POST", raw: new Blob([buf], { type: "audio/wav" }) });
  return String((data && data.text) || "").trim();
}
