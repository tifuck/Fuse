import { S, bindNewThread, draftKey } from './state.js';

const LABELS = {
  connecting: 'Connecting', reconnecting: 'Reconnecting', listening: 'Listening',
  thinking: 'Thinking', speaking: 'Speaking', paused: 'Paused',
};

// A call owns neither the composer nor the foreground run. Its only change
// of target is the server creating a chat for the first explicit handoff.
export function createCall({ createVoiceSession, picker, panels, sidebar, sync, dictation, render, meter = () => {} }) {
  let session = null, target, origin, made, state = '', paused = false, captions = false, caption = '';
  const draw = () => render({ state: paused ? 'paused' : state, captions, caption });
  const refresh = () => sync.reconcileThread().catch(sync.syncFailure);

  function clear() {
    if (!session) return;
    const old = session;
    session = null;
    state = caption = '';
    paused = captions = false;
    draw();
    return old;
  }

  function end() {
    clear()?.end();
  }

  function receive(event) {
    switch (event.type) {
      case 'level':
        if (!paused) meter(event.value);
        return;
      case 'ready':
        if (state === 'connecting' || state === 'reconnecting') state = 'listening';
        break;
      case 'state':
        if (!Object.hasOwn(LABELS, event.state)) return;
        state = event.state;
        if (state === 'paused') {
          paused = true;
          caption = '';
        }
        break;
      case 'caption':
        if (!captions || paused) return;
        caption = (event.role === 'user' ? 'You: ' : 'Fuse: ') + event.text;
        break;
      case 'notice':
        if (event.text) picker.setHint(event.text);
        // The voice failed: the words are all there is.
        if (event.captions && !captions) { captions = true; draw(); }
        if (target) refresh();
        return;
      case 'bound': {
        const id = event.thread_id;
        if (typeof id !== 'string' || !/^[\w-]+$/.test(id)) return end();
        if (target === id) return;
        if (target || S.currentId || origin !== draftKey() || S.loading || S.sending || S.pendingCreate) return end();
        target = id;
        bindNewThread(id);
        S.sessionId = 'thread-' + id;
        sync.setThreadUrl(id);
        refresh();
        return;
      }
      case 'error':
        picker.setHint(event.text || 'Call failed.', true);
        return end();
      case 'ended': return clear();
      default: return;
    }
    draw();
  }

  async function start() {
    if (session || !S.config.call) return;
    if (dictation?.active) return picker.setHint('Finish dictation before calling.', 'warn');
    const opening = S.navigation === 0 && globalThis.__fuseBootThread;
    if (S.loading || (!S.currentId && (opening || S.sending || S.pendingCreate))) return picker.setHint('Wait for the chat to open.', 'warn');
    if (S.memoryToggleTask || S.memoryToggleError) return picker.setHint('Confirm the memory setting before calling.', 'warn');
    if (!S.modelId) return picker.askForModel(false);
    globalThis.FuseChatSpeak?.stop();
    const project = sidebar.sessionProject();
    target = S.currentId;
    origin = draftKey();
    made = S.createdFrom;
    let current;
    try {
      current = session = createVoiceSession({ onEvent(message) {
        if (current && session === current) receive(message);
      } });
      state = 'connecting';
      draw();
      await current.start({
        thread_id: target, model: S.modelId, tools: panels.enabledTools(),
        context: S.threadContext, reasoning_effort: picker.currentEffort(),
        kind: project ? 'project' : 'chat', host_id: project?.host_id ?? null,
        project_id: project?.project_id ?? null, memory_off: Boolean(S.threadMemoryOff), paused: false,
      });
    } catch (error) {
      if (!current || session === current) receive({ type: 'error', text: error?.message });
    }
  }

  function pause() {
    if (!session || paused) return;
    paused = true;
    caption = '';
    draw();
    session.pause();
  }

  function togglePause() {
    if (!paused) return pause();
    paused = false;
    state = 'connecting';
    draw();
    session.resume();
  }

  return {
    start, end, pause, togglePause,
    get active() { return Boolean(session); },
    threadChanged(id) {
      if (!session || (id && id === target)) return;
      // A message typed in the blank chat the call began in made this one.
      if (!target && id && S.createdFrom !== made && S.createdFrom?.id === id && S.createdFrom.key === origin) {
        target = id;
        session.bind(id);
        return;
      }
      picker.setHint('Call ended: you left its chat.');
      end();
    },
    interrupt() {
      if (!paused && (state === 'speaking' || state === 'thinking')) session.interrupt();
      else pause();
    },
    toggleCaptions() { captions = !captions; caption = ''; draw(); },
  };
}

// Loudness (RMS, 0 to 1) as a bar's height: -50 dB is silence, -15 dB full.
export function barHeight(rms) {
  return Math.max(0, Math.min(1, (20 * Math.log10(rms || 1e-6) + 50) / 35));
}

export function createVoice(deps) {
  const find = selector => S.form.querySelector(selector);
  const button = find('[data-chat-call]');
  if (!button) return null;
  const mic = find('[data-chat-mic]');
  const bar = find('[data-call-bar]');
  const status = find('[data-call-status]');
  const pause = find('[data-call-pause]');
  const cc = find('[data-call-cc]');
  const line = find('[data-call-caption]');
  const wave = [...bar.querySelectorAll('.chat-call-wave i')];
  // The newest loudness stands in the middle and travels outward.
  let levels = [0, 0, 0];
  function meter(rms) {
    levels = [Math.max(barHeight(rms), levels[0] * 0.75), levels[0], levels[1]];
    bar.classList.add('is-live');
    wave.forEach((el, i) => el.style.setProperty('--level', levels[Math.abs(i - 2)].toFixed(2)));
  }
  const call = createCall({ ...deps, meter, render({ state, captions, caption }) {
    const active = Boolean(state);
    if (mic) mic.disabled = active;
    bar.hidden = !active;
    // Until a level comes for the new state (some phones send none of the
    // call's own voice) its plain animation runs.
    if (bar.dataset.state !== state) bar.classList.remove('is-live');
    bar.dataset.state = state;
    const label = LABELS[state] || '';
    if (status.textContent !== label) status.textContent = label;
    pause.title = state === 'paused' ? 'Resume call' : 'Pause call';
    pause.setAttribute('aria-label', pause.title);
    cc.setAttribute('aria-pressed', String(captions));
    if (line.textContent !== caption) line.textContent = caption;
    line.hidden = !caption;
    button.title = !active ? 'Call' : state === 'paused' ? 'Resume call' :
      state === 'speaking' || state === 'thinking' ? 'Interrupt voice' : 'Pause call';
    button.setAttribute('aria-label', button.title);
    button.classList.toggle('is-calling', active);
  } });
  button.hidden = false;
  button.addEventListener('click', () => {
    if (call.active) {
      if (bar.dataset.state === 'paused') call.togglePause();
      else call.interrupt();
    } else call.start();
  });
  pause.addEventListener('click', call.togglePause);
  cc.addEventListener('click', call.toggleCaptions);
  find('[data-call-end]').addEventListener('click', () => {
    call.end();
    button.focus({ preventScroll: true });
  });
  window.addEventListener('pagehide', call.end);
  return call;
}
