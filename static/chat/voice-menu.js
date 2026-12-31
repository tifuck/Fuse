import { S } from './state.js';
import { returnFocus } from './overlays.js';

const CLOSE = '<svg viewBox="0 0 16 16" width="14" height="14" aria-hidden="true"><path d="M3.5 3.5l9 9M12.5 3.5l-9 9" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"/></svg>';

function make(tag, className, text) {
  const el = document.createElement(tag);
  el.className = className;
  if (text) el.textContent = text;
  return el;
}

// The live meter's menu: whose voice it is, and whether its words are shown.
// Built when it opens, since a voice server may have changed its list.
export function createVoiceMenu({ anchor, net, picker, composer, overlays, captions }) {
  let menu = null;

  function close() {
    if (!menu) return;
    const old = menu;
    menu = null;
    anchor.setAttribute('aria-expanded', 'false');
    document.removeEventListener('pointerdown', outside, true);
    window.removeEventListener('resize', place);
    S.pickerSheetQuery.removeEventListener('change', close);
    overlays.armOverlayGhost(old.querySelector('.chat-menu-close'));
    overlays.overlayDrop('voice');
    returnFocus(old, anchor);
    old.remove();
  }

  function outside(event) {
    if (!menu.contains(event.target) && !anchor.contains(event.target)) close();
  }

  function place() {
    composer.placeComposerPop(menu, anchor, 24 * 16, true);
  }

  function mark(list, id) {
    const all = [...list.querySelectorAll('[data-voice]')];
    const on = all.find(btn => btn.dataset.voice === id) || all[0];
    for (const btn of all) {
      btn.classList.toggle('is-on', btn.dataset.voice === id);
      btn.setAttribute('aria-checked', String(btn.dataset.voice === id));
      btn.tabIndex = btn === on ? 0 : -1;
    }
    return on;
  }

  function fill(list, { voices, voice }) {
    let group = null;
    list.replaceChildren(...voices.flatMap(v => {
      const btn = make('button', 'chat-mode-opt');
      btn.type = 'button';
      btn.dataset.voice = v.id;
      btn.setAttribute('role', 'radio');
      const name = make('span', 'chat-mode-name chat-voice-name', v.name);
      if (v.about) name.append(make('span', 'chat-voice-about', v.about));
      btn.append(make('span', 'chat-mode-mark'), name);
      if (v.group === group) return [btn];
      group = v.group;
      return group ? [make('p', 'chat-voice-group', group), btn] : [btn];
    }));
    let picked = voice, asked = 0;
    async function pick(btn) {
      const id = btn.dataset.voice, mine = ++asked;
      mark(list, id);
      btn.focus({ preventScroll: true });
      btn.scrollIntoView({ block: 'nearest' });
      if (id === picked) return;
      try {
        await net.api('/speech/voice', { method: 'PUT', body: JSON.stringify({ voice: id }) });
        picked = id;
      } catch (error) {
        if (mine !== asked) return;
        mark(list, picked);
        picker.setHint(error.message || 'Could not change the voice.', true);
      }
    }
    list.addEventListener('click', event => {
      const btn = event.target.closest('[data-voice]');
      if (btn) pick(btn);
    });
    // Arrows only move: each pick is heard, so it takes Enter or Space.
    list.addEventListener('keydown', event => {
      const step = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[event.key];
      if (!step) return;
      event.preventDefault();
      const all = [...list.querySelectorAll('[data-voice]')];
      all[(all.indexOf(document.activeElement) + step + all.length) % all.length].focus();
    });
    const on = mark(list, voice);
    place();
    on?.scrollIntoView({ block: 'nearest' });
  }

  async function open() {
    picker.closePicker();
    const sheet = S.pickerSheetQuery.matches;
    menu = make('div', 'chat-perms-menu chat-voice-menu' + (sheet ? ' is-sheet' : ''));
    menu.setAttribute('role', 'dialog');
    menu.setAttribute('aria-label', 'Call voice');
    menu.tabIndex = -1;
    const head = make('div', 'chat-picker-head');
    const shut = make('button', 'chat-menu-close');
    shut.type = 'button';
    shut.setAttribute('aria-label', 'Close');
    shut.innerHTML = CLOSE;
    shut.addEventListener('click', close);
    head.append(make('p', '', 'Voice'), shut);
    const list = make('div', 'chat-mode-list chat-voice-list');
    list.setAttribute('role', 'radiogroup');
    list.setAttribute('aria-label', 'Voice');
    list.append(make('p', 'chat-voice-group', 'Loading voices…'));
    const foot = make('div', 'chat-perms-foot chat-mode-foot');
    const cc = make('button', 'chat-mode-default');
    cc.type = 'button';
    const paint = () => {
      cc.textContent = captions.on ? 'Hide captions' : 'Show captions';
      cc.setAttribute('aria-pressed', String(captions.on));
    };
    cc.addEventListener('click', () => { captions.toggle(); paint(); });
    paint();
    foot.append(make('p', 'chat-perms-hint', 'Read aloud uses it too.'), cc);
    menu.append(head, list, foot);
    menu.addEventListener('keydown', event => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      event.stopPropagation();
      close();
      anchor.focus({ preventScroll: true });
    });
    overlays.attachSheetSwipe(menu, '.chat-picker-head', () => sheet, close);
    // A sheet covers the phone from the chat root: the composer would contain it.
    (sheet ? S.root : anchor.parentElement).append(menu);
    if (sheet) globalThis.FuseBack?.open('chat:voice', close);
    anchor.setAttribute('aria-expanded', 'true');
    document.addEventListener('pointerdown', outside, true);
    window.addEventListener('resize', place);
    S.pickerSheetQuery.addEventListener('change', close);
    place();
    menu.focus({ preventScroll: true });
    const mine = menu;
    try {
      const found = await net.api('/speech/voices');
      if (menu !== mine) return;
      if (found.voices.length) fill(list, found);
      else list.replaceChildren(make('p', 'chat-voice-group', 'This speech server has one voice.'));
    } catch (error) {
      if (menu === mine) list.replaceChildren(make('p', 'chat-voice-group', error.message || 'Could not load the voices.'));
    }
  }

  return { close, toggle: () => (menu ? close() : open()) };
}
