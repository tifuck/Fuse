// One call at a time. Only the host can install the bridge for its selected
// Fuse origin; never use it from a child frame or pass credentials through it.
function nativeBridge() {
  if (window !== window.top || window.location.protocol !== "https:") return null;
  const android = window.FuseVoiceNative;
  const ios = window.webkit?.messageHandlers?.fuseVoice;
  if (typeof android?.postMessage === "function") return msg => android.postMessage(JSON.stringify(msg));
  if (typeof ios?.postMessage === "function") return msg => ios.postMessage(msg);
  return null;
}

export function createVoiceSession({ onEvent }) {
  let call = null;
  function end() { call?.end(); }
  function emit(msg) {
    if (msg.type === "ended") {
      window.removeEventListener("pagehide", end);
      call = null;
    }
    onEvent(msg);
  }
  function start(payload) {
    if (call) return;
    const post = nativeBridge();
    call = post ? nativeCall(post, emit) : browserCall(emit);
    window.addEventListener("pagehide", end);
    const msg = { type: "start", thread_id: payload.thread_id ?? null, paused: Boolean(payload.paused) };
    for (const field of ["model", "tools", "context", "reasoning_effort", "kind", "host_id", "project_id", "memory_off"]) {
      if (payload[field] !== undefined) msg[field] = payload[field];
    }
    emit({ type: "state", state: "connecting" });
    return call?.start(msg);
  }
  return { start, pause: () => call?.pause(), resume: () => call?.resume(), interrupt: () => call?.interrupt(), bind: id => call?.bind(id), end };
}

function nativeCall(post, emit) {
  let ended = false;
  function finish(error) {
    if (ended) return;
    ended = true;
    window.removeEventListener("fuse-voice", receive);
    if (error) emit(error);
    emit({ type: "ended" });
  }
  function receive({ detail }) {
    if (detail?.type === "ended") finish();
    else if (detail?.type === "error") finish(detail);
    else if (["state", "caption", "notice", "ready", "bound", "level"].includes(detail?.type)) emit(detail);
  }
  function send(msg) {
    try { post(msg); }
    catch (_) { finish({ type: "error", text: "Could not reach the voice call service." }); }
  }
  return {
    start(msg) { window.addEventListener("fuse-voice", receive); send(msg); },
    pause() { send({ type: "pause" }); },
    resume() { send({ type: "resume" }); },
    interrupt() { send({ type: "interrupt" }); },
    bind(id) { send({ type: "bind", thread_id: id }); },
    end() { send({ type: "end" }); finish(); },
  };
}

function browserCall(emit) {
  let settings, ctx, stream, capture, socket, output;
  let ended = false, ready = false, paused = false, resuming = false;
  let state = "connecting", shown = "connecting";
  let timer = 0, retries = 0, blocked = 0;
  const queue = [];
  let audioId = null, playing = null;

  function update() {
    if (ended) return;
    for (const track of stream?.getAudioTracks() || []) track.enabled = ready && !paused;
    // Generation may finish before even the first MP3 has decoded.
    const next = paused ? "paused" : playing ? "speaking" : queue.length ? shown : state;
    if (shown === next) return;
    shown = next;
    emit({ type: "state", state: next });
  }

  function flush() {
    audioId = null;
    queue.length = 0;
    if (playing) {
      playing.onended = null;
      playing.stop();
      playing.disconnect();
      playing = null;
    }
  }

  function disconnect() {
    window.clearTimeout(timer);
    ready = resuming = false;
    blocked = 0;
    flush();
    const old = socket;
    socket = null;
    if (old) {
      old.onopen = old.onmessage = old.onclose = null;
      old.close();
    }
  }

  function finish(error) {
    if (ended) return;
    ended = true;
    send({ type: "end" });
    disconnect();
    if (capture) {
      capture.onprocessorerror = capture.port.onmessage = null;
      capture.port.close();
      capture.disconnect();
    }
    for (const track of stream?.getTracks() || []) {
      track.onended = null;
      track.stop();
    }
    if (ctx) {
      ctx.onstatechange = null;
      ctx.close().catch(() => {});
    }
    if (error) emit({ type: "error", text: error });
    emit({ type: "ended" });
  }

  function lost(code) {
    if (ended) return;
    disconnect();
    if (code === 1000) return finish();
    if (code >= 4000 || [1002, 1003, 1007, 1008, 1009, 1010].includes(code) || retries >= 8) {
      return finish("Could not keep the voice call connected.");
    }
    state = "reconnecting";
    timer = window.setTimeout(connect, Math.min(4000, 500 * 2 ** retries++));
    update();
  }

  function send(msg) {
    if (socket?.readyState !== 1) return;
    try { socket.send(msg instanceof ArrayBuffer ? msg : JSON.stringify(msg)); }
    catch (_) { lost(); }
  }

  // How loud the one talking is, 0 to 1: the call itself while it speaks, else
  // the microphone. Microphone frames are the clock (every 20 ms).
  let odd = false;
  function meter(pcm) {
    odd = !odd;
    if (odd) return;
    let samples = pcm, scale = 32768;
    if (playing) {
      output.getFloatTimeDomainData(samples = output.buffer);
      scale = 1;
    }
    let sum = 0;
    for (const sample of samples) sum += sample * sample;
    emit({ type: "level", value: Math.sqrt(sum / samples.length) / scale });
  }

  function frame({ data }) {
    if (ready && !paused) meter(data);
    if (!ready || paused || socket?.readyState !== 1 || ctx.state !== "running") return;
    // Drop, never queue or replay, if half a second of PCM is already waiting.
    if (socket.bufferedAmount > 16000) {
      if (++blocked >= 150) lost();
      return;
    }
    blocked = 0;
    const pcm = new DataView(data.buffer);
    for (let i = 0; i < data.length; i++) pcm.setInt16(i * 2, data[i], true);
    send(pcm.buffer);
  }

  // The head owns both the asynchronous decode and its ended callback. A
  // pause, barge-in or disconnect invalidates both, even if IDs get reused.
  async function play() {
    const item = queue[0];
    try {
      const buffer = await ctx.decodeAudioData(item.data);
      if (queue[0] !== item) return;
      const source = ctx.createBufferSource();
      source.buffer = buffer;
      source.connect(output);
      source.onended = () => {
        if (queue[0] !== item) return;
        source.disconnect();
        playing = null;
        queue.shift();
        send({ type: "heard", id: item.id });
        if (queue.length) play();
        else update();
      };
      source.start();
      playing = source;
      update();
    } catch (_) {
      if (queue[0] === item) finish("Could not play voice audio.");
    }
  }

  function receive({ data }) {
    if (data instanceof ArrayBuffer) {
      // The matching header may have been flushed between the two messages.
      if (audioId === null) return;
      if (queue.length >= 32) return finish("Too much voice audio waiting to play.");
      queue.push({ id: audioId, data });
      audioId = null;
      if (queue.length === 1) play();
      return;
    }
    let msg;
    try { msg = JSON.parse(data); } catch (_) { return finish("Invalid voice call response."); }
    audioId = null;
    switch (msg?.type) {
      case "ready":
        ready = true;
        window.clearTimeout(timer);
        // A socket that repeatedly drops just after ready still exhausts retries.
        timer = window.setTimeout(() => { retries = 0; }, 15000);
        state = "listening";
        emit(msg);
        update();
        break;
      case "state":
        // A pause acknowledgement can cross a local resume, and vice versa.
        if (msg.state === "paused" && !resuming) {
          paused = true;
          flush();
        } else if (!paused && (msg.state === "listening" || msg.state === "thinking")) {
          resuming = false;
          state = msg.state;
        }
        update();
        break;
      case "audio":
        if (ready && !paused && Number.isSafeInteger(msg.id)) audioId = msg.id;
        break;
      case "interrupt": flush(); update(); break;
      case "bound": settings.thread_id = msg.thread_id; emit(msg); break;
      case "caption": if (!paused) emit(msg); break;
      case "notice": emit(msg); break;
      case "error": finish(msg.text || "Voice call failed."); break;
      case "ended": finish(); break;
    }
  }

  function connect() {
    if (ended) return;
    const url = new URL("/chat/call", window.location.href);
    url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
    try { socket = new window.WebSocket(url); }
    catch (_) { return finish("Could not open a voice call."); }
    socket.binaryType = "arraybuffer";
    socket.onopen = () => send({ ...settings, paused });
    socket.onmessage = receive;
    socket.onclose = event => lost(event.code);
    timer = window.setTimeout(lost, 15000);
  }

  function pause() {
    if (paused || ended) return;
    paused = true;
    resuming = false;
    flush();
    send({ type: "pause" });
    update();
  }

  async function resume() {
    if (!paused || ended) return;
    if (ctx && ctx.state !== "running") {
      try { await ctx.resume(); }
      catch (_) { return finish("Could not resume call audio."); }
      if (ended || !paused) return;
      if (ctx.state !== "running") { shown = ""; return update(); } // another app still holds the audio
    }
    paused = false;
    resuming = socket?.readyState === 1;
    if (ready) state = "listening";
    send({ type: "resume" });
    update();
  }

  async function start(msg) {
    paused = msg.paused;
    const media = window.navigator.mediaDevices;
    if (!media?.getUserMedia || !window.AudioWorkletNode || !window.AudioContext) {
      return finish("Voice calls need a browser with microphone access over HTTPS.");
    }
    try {
      settings = { ...msg, call_id: window.crypto.randomUUID() };
      stream = await media.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      if (ended) { stream.getTracks().forEach(track => track.stop()); return; }
      update();
      const micLost = () => finish("Microphone disconnected. Start the call again.");
      for (const track of stream.getAudioTracks()) track.onended = micLost;
      // Only once the microphone is open: Android then plays this as the call,
      // on the speaker at the volume its keys change. Opened before, it stays
      // on the media stream, which can be silent. A page that is recording may
      // play sound without a tap.
      ctx = new window.AudioContext();
      output = ctx.createAnalyser();
      output.fftSize = 1024;
      output.buffer = new Float32Array(1024);
      output.connect(ctx.destination);
      await ctx.audioWorklet.addModule(new URL("./dictation-worklet.js", import.meta.url));
      if (ended) return;
      capture = new window.AudioWorkletNode(ctx, "dictation-capture");
      capture.port.onmessage = frame;
      capture.onprocessorerror = micLost;
      ctx.createMediaStreamSource(stream).connect(capture);
      capture.connect(ctx.destination);
      if (ctx.state !== "running") await Promise.race([ctx.resume(), new Promise(done => window.setTimeout(done, 1000))]);
      if (ended) return;
      ctx.onstatechange = () => {
        if (ctx.state === "closed") finish("Call audio closed unexpectedly.");
        else if (ctx.state !== "running") pause();
      };
      ctx.onstatechange();
      connect();
    } catch (err) {
      finish(err.name === "NotAllowedError" ? "Allow microphone access to start a call." : "Could not start the microphone.");
    }
  }

  return { start, pause, resume, interrupt() { flush(); send({ type: "interrupt" }); update(); },
    bind(id) { settings.thread_id = id; send({ type: "bind", thread_id: id }); }, end: () => finish() };
}
