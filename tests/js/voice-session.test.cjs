const { test } = require('node:test');
const assert = require('node:assert/strict');

const tick = () => new Promise(resolve => setImmediate(resolve));
const settings = {
  thread_id: null, model: 'chosen', tools: true, context: 8192, reasoning_effort: 'low',
  kind: 'chat', host_id: null, project_id: null, memory_off: true,
};

async function setup(t, options = {}) {
  const { createVoiceSession } = await import('../../static/chat/voice-session.js');
  const events = [], sockets = [], sources = [], timers = new Set();
  const track = { enabled: true, stop() { this.stopped = true; } };
  const stream = { getTracks: () => [track], getAudioTracks: () => [track] };
  const mediaDevices = { getUserMedia(opts) { this.constraints = opts; return options.mic || stream; } };
  const port = { close() { this.closed = true; } };
  const audio = {
    state: 'running',
    audioWorklet: { async addModule(url) { this.url = url; } },
    async resume() { this.state = 'running'; },
    async close() { this.state = 'closed'; },
    createMediaStreamSource() { return { connect() {} }; },
    createAnalyser() { return { connect() {}, getFloatTimeDomainData: samples => samples.fill(0.5) }; },
    async decodeAudioData(data) { return new Uint8Array(data)[0]; },
    createBufferSource() {
      return { connect() {}, disconnect() {}, start() { sources.push(this); }, stop() { this.stopped = true; } };
    },
  };
  class Socket {
    constructor(url) { this.url = url.href; sockets.push(this); }
    sent = [];
    open() { this.readyState = 1; this.onopen(); }
    send(data) { this.sent.push(typeof data === 'string' ? JSON.parse(data) : data); }
    close() { this.readyState = 3; }
    message(msg) { this.onmessage({ data: JSON.stringify(msg) }); }
    phrase(id, byte) {
      this.message({ type: 'audio', id });
      this.onmessage({ data: Uint8Array.of(byte).buffer });
    }
    ready() { this.open(); this.message({ type: 'ready' }); }
  }
  const host = global.window = Object.assign(new EventTarget(), {
    location: new URL('https://fuse.test/chat?thread=other'),
    navigator: { mediaDevices },
    crypto: { randomUUID: () => require('node:crypto').randomUUID() },
    WebSocket: Socket,
    AudioContext: class { constructor() { audio.made = true; return audio; } },
    AudioWorkletNode: class { port = port; connect() {} disconnect() {} },
    setTimeout(fn) { timers.add(fn); return fn; },
    clearTimeout(fn) { timers.delete(fn); },
  }, options.host);
  host.top = options.subframe ? {} : host;
  const runTimer = () => {
    assert.equal(timers.size, 1);
    const [fn] = timers;
    timers.delete(fn);
    fn();
  };
  const session = createVoiceSession({ onEvent: msg => events.push(msg) });
  t.after(() => { session.end(); delete global.window; });
  session.start({ ...settings, unrelated: 'not part of the protocol' });
  await tick();
  const frame = () => port.onmessage({ data: new Int16Array(320).fill(-2) });
  const state = () => events.filter(e => e.type === 'state').at(-1).state;
  return { session, events, state, track, mediaDevices, port, frame, audio, sources, sockets, ws: sockets[0], runTimer, timers, host };
}

test('only fresh 20 ms PCM reaches the same-origin socket after ready, including during speech', async t => {
  const { ws, audio, mediaDevices, frame, sources } = await setup(t);
  assert.equal(ws.url, 'wss://fuse.test/chat/call');
  assert.equal(ws.binaryType, 'arraybuffer');
  assert.equal(mediaDevices.constraints.audio.echoCancellation, true);
  assert.match(audio.audioWorklet.url.pathname, /dictation-worklet\.js$/);
  ws.open();
  frame();
  ws.message({ type: 'ready' });
  ws.bufferedAmount = 100000;
  frame();
  const { call_id } = ws.sent[0];
  assert.match(call_id, /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/);
  assert.deepEqual(ws.sent, [{ ...settings, type: 'start', paused: false, call_id }]);
  ws.bufferedAmount = 0;
  ws.phrase(1, 5);
  await tick();
  assert.equal(sources.length, 1);
  frame();
  assert.equal(ws.sent.length, 2);
  assert.equal(ws.sent[1].byteLength, 640);
  assert.deepEqual([...new Uint8Array(ws.sent[1], 0, 2)], [254, 255]);
});

test('speaking outlasts generation; heard follows each actual playback end in order', async t => {
  const { ws, sources, state } = await setup(t);
  ws.ready();
  ws.message({ type: 'state', state: 'thinking' });
  ws.phrase(0, 8);
  ws.phrase(42, 9);
  ws.message({ type: 'state', state: 'listening' });
  assert.equal(state(), 'thinking');
  await tick();
  assert.equal(state(), 'speaking');
  assert.deepEqual(sources.map(s => s.buffer), [8]);
  assert.equal(ws.sent.length, 1);
  sources[0].onended();
  await tick();
  assert.equal(state(), 'speaking');
  assert.deepEqual(sources.map(s => s.buffer), [8, 9]);
  assert.deepEqual(ws.sent.slice(1), [{ type: 'heard', id: 0 }]);
  sources[1].onended();
  assert.deepEqual(ws.sent.at(-1), { type: 'heard', id: 42 });
  assert.equal(state(), 'listening');
});

test('level is the microphone, or the call itself while it speaks, and stops with a pause', async t => {
  const { ws, port, session, events } = await setup(t);
  const mic = () => { for (let i = 0; i < 2; i++) port.onmessage({ data: new Int16Array(320).fill(-8192) }); };
  const levels = () => events.filter(e => e.type === 'level').map(e => e.value);
  mic();
  assert.deepEqual(levels(), []);
  ws.ready();
  mic();
  ws.phrase(1, 1);
  await tick();
  mic();
  session.pause();
  mic();
  assert.deepEqual(levels(), [0.25, 0.5]);
});

test('interrupt invalidates in-flight decoding, current output and queued phrases, never acknowledging them', async t => {
  const { session, ws, sources, state } = await setup(t);
  ws.ready();
  ws.phrase(1, 1);
  ws.message({ type: 'interrupt' });
  ws.phrase(1, 2);
  ws.phrase(2, 3);
  await tick();
  assert.deepEqual(sources.map(s => s.buffer), [2]);
  const lateEnd = sources[0].onended;
  session.interrupt();
  assert.ok(sources[0].stopped);
  lateEnd();
  await tick();
  assert.equal(state(), 'listening');
  assert.equal(sources.length, 1);
  assert.deepEqual(ws.sent.slice(1), [{ type: 'interrupt' }]);
});

test('system interruption pauses without hanging up; only explicit resume restarts capture', async t => {
  const { session, ws, audio, track, frame, sources, state } = await setup(t);
  ws.ready();
  ws.phrase(4, 4);
  await tick();
  audio.state = 'interrupted';
  audio.onstatechange();
  assert.equal(state(), 'paused');
  assert.ok(sources[0].stopped);
  assert.equal(track.enabled, false);
  ws.phrase(5, 5);
  frame();
  await session.resume();
  assert.equal(audio.state, 'running');
  assert.equal(track.enabled, true);
  assert.equal(sources.length, 1);
  assert.deepEqual(ws.sent.slice(1), [{ type: 'pause' }, { type: 'resume' }]);
  frame();
  assert.ok(ws.sent.at(-1) instanceof ArrayBuffer);
});

test('reconnect preserves bound chat and pause, never carries over input or playback', async t => {
  const { session, ws, state, frame, events, sockets, sources, runTimer, track } = await setup(t);
  ws.ready();
  const bound = { type: 'bound', thread_id: 'public-id' };
  ws.message(bound);
  assert.deepEqual(events.at(-1), bound);
  ws.phrase(1, 1);
  ws.onclose({ code: 1006 });
  assert.equal(state(), 'reconnecting');
  frame();
  session.pause();
  runTimer();
  const next = sockets[1];
  next.ready();
  frame();
  assert.equal(track.enabled, false);
  assert.equal(state(), 'paused');
  assert.deepEqual(next.sent, [{ ...settings, type: 'start', call_id: ws.sent[0].call_id, thread_id: 'public-id', paused: true }]);
  await session.resume();
  assert.equal(track.enabled, true);
  assert.equal(sources.length, 0);
  assert.deepEqual(next.sent.slice(1), [{ type: 'resume' }]);
});

test('repeated brief connections exhaust retries and release the microphone', async t => {
  const { sockets, runTimer, timers, events, track } = await setup(t);
  for (let i = 0; i < 9; i++) {
    sockets[i].ready();
    sockets[i].onclose({ code: [1012, 1006, 1001, 1011][i % 4] });
    if (i < 8) runTimer();
  }
  assert.equal(timers.size, 0);
  assert.equal(track.stopped, true);
  assert.deepEqual(events.slice(-2).map(e => e.type), ['error', 'ended']);
});

test('a server hangup releases audio and the socket without reconnecting or reporting an error', async t => {
  const { ws, sources, events, timers, track, audio } = await setup(t);
  ws.ready();
  ws.phrase(1, 4);
  await tick();
  ws.message({ type: 'ended' });
  assert.ok(track.stopped && sources[0].stopped);
  assert.equal(ws.readyState, 3);
  assert.equal(audio.state, 'closed');
  assert.equal(events.at(-1).type, 'ended');
  assert.ok(!events.some(e => e.type === 'error'));
  assert.equal(timers.size, 0);
});

test('a call moved to another device cannot reconnect and reclaim it', async t => {
  const { ws, events, timers, track } = await setup(t);
  ws.ready();
  ws.onclose({ code: 4409 });
  assert.equal(timers.size, 0);
  assert.equal(track.stopped, true);
  assert.equal(events.at(-1).type, 'ended');
});

test('fatal response closes once, stops playback, and never reconnects', async t => {
  const { ws, sources, port, track, audio, timers, events, session } = await setup(t);
  ws.ready();
  ws.phrase(1, 3);
  await tick();
  ws.message({ type: 'error', text: 'Speech unavailable.' });
  session.end();
  assert.ok(sources[0].stopped && port.closed && track.stopped);
  assert.equal(audio.state, 'closed');
  assert.equal(ws.readyState, 3);
  assert.equal(timers.size, 0);
  assert.deepEqual(events.slice(-2), [{ type: 'error', text: 'Speech unavailable.' }, { type: 'ended' }]);
});

test('leaving while permission is pending releases even a late microphone grant', async t => {
  let grant;
  const mic = new Promise(resolve => { grant = resolve; });
  const { host, session, sockets, events, audio } = await setup(t, { mic });
  session.pause();
  await session.resume();
  assert.equal(audio.made, undefined); // Android: output opened before the microphone is not the call's
  host.dispatchEvent(new Event('pagehide'));
  let stopped = false;
  grant({ getTracks: () => [{ stop() { stopped = true; } }] });
  await tick();
  assert.ok(stopped);
  assert.equal(sockets.length, 0);
  assert.equal(events.at(-1).type, 'ended');
});

for (const platform of ['Android', 'iOS']) {
  test(`${platform} bridge owns media and transport; only protocol fields cross the bridge`, async t => {
    const sent = [];
    const bridge = platform === 'Android'
      ? { FuseVoiceNative: { postMessage: value => sent.push(JSON.parse(value)) } }
      : { webkit: { messageHandlers: { fuseVoice: { postMessage: msg => sent.push(msg) } } } };
    const { session, host, mediaDevices, sockets, events } = await setup(t, { host: bridge });
    assert.equal(mediaDevices.constraints, undefined);
    assert.equal(sockets.length, 0);
    const detail = { type: 'caption', role: 'user', text: 'hello' };
    host.dispatchEvent(new CustomEvent('fuse-voice', { detail }));
    assert.deepEqual(events.at(-1), detail);
    session.pause(); session.resume(); session.interrupt(); session.end();
    host.dispatchEvent(new CustomEvent('fuse-voice', { detail }));
    assert.equal(events.at(-1).type, 'ended');
    assert.deepEqual(sent, [
      { ...settings, type: 'start', paused: false }, { type: 'pause' }, { type: 'resume' }, { type: 'interrupt' }, { type: 'end' },
    ]);
  });
}

test('a child frame never invokes the native bridge', async t => {
  const sent = [];
  const { ws } = await setup(t, { subframe: true, host: { FuseVoiceNative: { postMessage: msg => sent.push(msg) } } });
  assert.ok(ws);
  assert.deepEqual(sent, []);
});
