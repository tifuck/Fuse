// Live surfaces keep the same character and blink clocks across status changes.
// Static previews and embedded choices need only the string renderer.
import { render, STATES } from './render.js';

export function setPose(svg, next) {
  const current = STATES.find(state => svg.classList.contains('st-' + state));
  if (!current || current === next || !STATES.includes(next)) return;

  // A state can interrupt a head turn, twitch or jump mid-frame. Start the
  // handoff at that actual pose and let the new motion take over underneath.
  const moving = !svg.classList.contains('mo-still') && !matchMedia('(prefers-reduced-motion: reduce)').matches;
  const before = new Map();
  if (moving) {
    const actor = svg.querySelector('.actor');
    const parts = new Set(svg.querySelectorAll('.actor,.head,.silhouette,.parts>path,.rest,.av-focus,.gaze,.features'));
    for (const animation of actor.getAnimations({ subtree: true })) parts.add(animation.effect.target);
    for (const part of parts) {
      const style = getComputedStyle(part);
      before.set(part, { transform: style.transform, transformOrigin: style.transformOrigin, d: style.d });
    }
  }
  svg.classList.replace('st-' + current, 'st-' + next);
  if (moving && (current === 'sleeping' || next === 'sleeping')) {
    const closing = next === 'sleeping';
    for (const cel of svg.querySelectorAll('.gaze > g > g')) {
      const open = Number(cel.classList.contains('open-eyes'));
      const half = Number(cel.classList.contains('mid-eyes'));
      const shut = Number(cel.classList.contains('closed-eyes'));
      cel.animate({ opacity: closing ? [open, half, shut] : [shut, half, open] }, {
        duration: 160, easing: 'steps(2, jump-end)',
      });
    }
  }
  for (const [part, previous] of before) {
    const style = getComputedStyle(part);
    const start = {};
    if (previous.transform !== style.transform) {
      start.transform = previous.transform;
      start.transformOrigin = previous.transformOrigin;
    }
    if (previous.d && previous.d !== style.d) start.d = previous.d;
    if (Object.keys(start).length) part.animate([start, {}], { duration: 230, easing: 'ease-out' });
  }
}

export function paintPortrait(button, look, state, uid) {
  const key = JSON.stringify(look);
  const svg = button.querySelector('.av');
  if (svg && button.dataset.look === key) {
    setPose(svg, state);
    return;
  }
  button.removeAttribute('data-pet');
  button.dataset.look = key;
  button.innerHTML = render(look, state, { uid, live: true });
}
