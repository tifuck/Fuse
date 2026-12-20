import { catalog, colors, normalize, render, STATES } from '../avatar/render.js';
import { ANIMALS } from '../avatar/models.js';
import { portrait } from './controls.js';
import { paintPortrait } from '../avatar/pose.js';
import { ICONS } from './cards.js';
import { selectableAnimals, shuffleLook } from './setup-flow.js';

const ACTIONS = {
  yarn: 'Chase yarn', book: 'Read a book', bubble: 'Blow bubbles', nap: 'Take a nap',
  hop: 'Hop', slide: 'Glide', sniff: 'Smell a flower', scan: 'Scan',
  peck: 'Find a snack', ball: 'Bounce a ball', firefly: 'Follow a spark',
};
const STATES_TEXT = ['Idle', 'Thinking', 'Working', 'Needs you', 'Celebrating', 'Error', 'Sleeping'];
const shapes = ['ghost', 'cat', 'skull', 'robot', 'wolf', 'axolotl', 'android', 'fox'];
const others = selectableAnimals(catalog).filter(id => !shapes.includes(id));
const dice = `<button type="button" data-remix title="Surprise me" aria-label="Surprise me">${ICONS.dice}</button>`;
const list = (options) => options.map(o => `<option value="${o.id}">${o.label}</option>`).join('');
const radio = (key, label, value, contents) => `<button type="button" role="radio" data-${key}="${value}" aria-label="${label}" title="${label}">${contents}</button>`;

export function mountPicker(host, { spec, onChange }) {
  const original = normalize(spec);
  let look = original;
  let expanded = false;
  let keepColor = false;
  host.innerHTML = `<div class="cast-studio">
    <div class="cast-stage">
      <button type="button" data-restore disabled>Reset</button>${dice}
      <button type="button" data-portrait aria-label="Pet your companion"></button>
      <div class="cast-playback"><button type="button" data-trick></button>
        <select data-scene aria-label="Preview activity">${list(STATES.map((id, i) => ({id, label: STATES_TEXT[i]})))}</select>
      </div>
    </div>
    <div class="cast-line"><b>Character</b><button type="button" data-expand></button></div>
    <div class="cast-faces" role="radiogroup" aria-label="Character"></div>
    <div class="cast-line"><b>Colour</b><span data-shade></span></div>
    <div class="cast-paint" role="radiogroup" aria-label="Colour">${catalog.palettes.map(p =>
      radio('palette', p.label, p.id, `<i style="--chip:${p.color || 'var(--original)'}"></i>`)).join('')}</div>
    <div class="cast-mix" hidden><label>Body<input type="color" data-color="body"></label><label>Accent<input type="color" data-color="accent"></label></div>
    <div class="cast-line cast-fields">
      <label>Accessory<select data-extra>${list(catalog.accessories)}</select></label>
      <label>Motion<select data-speed>${list(catalog.motions)}</select></label>
    </div>
  </div>`;
  const $ = s => host.querySelector(s);
  const stage = $('.cast-stage'), faces = $('.cast-faces'), paint = $('.cast-paint');
  const scene = $('[data-scene]'), hero = $('[data-portrait]'), expand = $('[data-expand]');
  const trick = $('[data-trick]'), mix = $('.cast-mix');
  const play = portrait(hero);

  function preview() {
    const character = ANIMALS[look.animal];
    stage.style.setProperty('--wash', colors(look).body);
    paintPortrait(hero, look, scene.value);
    trick.textContent = character.action || ACTIONS[character.trick];
    trick.hidden = look.motion === 'still';
    $('[data-restore]').disabled = JSON.stringify(look) === JSON.stringify(original);
  }

  function drawFaces() {
    const clipped = others.includes(look.animal) ? [...shapes.slice(0, -1), look.animal] : shapes;
    const ids = expanded ? [...shapes, ...others] : clipped;
    faces.innerHTML = ids.map(animal => radio('animal', ANIMALS[animal].name, animal, render({animal, motion:'still'}, 'idle'))).join('');
    expand.textContent = expanded ? 'Show fewer' : `All ${shapes.length + others.length} characters`;
    expand.setAttribute('aria-expanded', String(expanded));
  }

  function sync() {
    if (!faces.querySelector(`[data-animal="${look.animal}"]`)) drawFaces();
    for (const button of host.querySelectorAll('[role=radio]')) {
      const selected = button.dataset.animal === look.animal || button.dataset.palette === look.palette;
      button.setAttribute('aria-checked', String(selected));
      button.tabIndex = selected ? 0 : -1;
    }
    if (!faces.querySelector('[aria-checked=true]')) faces.firstElementChild.tabIndex = 0;
    paint.style.setProperty('--original', ANIMALS[look.animal].color);
    $('[data-shade]').textContent = catalog.palettes.find(p => p.id === look.palette).label;
    $('[data-speed]').value = look.motion;
    $('[data-extra]').value = look.accessory;
    mix.hidden = look.palette !== 'custom';
    if (!mix.hidden) {
      const c = colors(look);
      for (const field of mix.querySelectorAll('input')) field.value = c[field.dataset.color];
    }
    preview();
  }

  function change(next) {
    look = normalize(next);
    sync();
    onChange(look);
  }
  scene.onchange = preview;
  expand.onclick = () => { expanded = !expanded; drawFaces(); sync(); };
  $('[data-restore]').onclick = () => { scene.value = 'idle'; keepColor = false; change(original); };
  $('[data-remix]').onclick = () => { keepColor = false; change(shuffleLook(catalog, look)); };
  $('[data-extra]').onchange = e => change({ ...look, accessory: e.target.value });
  $('[data-speed]').onchange = e => change({ ...look, motion: e.target.value });
  trick.onclick = () => {
    scene.value = 'idle';
    preview();
    play();
  };
  faces.onclick = e => {
    const tile = e.target.closest('[data-animal]');
    if (tile && tile.dataset.animal !== look.animal) {
      change({ ...look, animal: tile.dataset.animal, palette: keepColor ? look.palette : 'natural' });
    }
  };
  paint.onclick = e => {
    const tile = e.target.closest('[data-palette]');
    if (!tile) return;
    const palette = tile.dataset.palette;
    keepColor = true;
    const { body, accent } = colors(look);
    change({ ...look, palette, body, accent });
  };
  mix.oninput = e => {
    keepColor = true;
    change({ ...look, [e.target.dataset.color]: e.target.value });
  };
  host.onkeydown = e => {
    const tile = e.target.closest('[role=radio]');
    if (!tile || !e.key.startsWith('Arrow')) return;
    const group = tile.parentElement;
    const width = getComputedStyle(group).gridTemplateColumns.split(' ').length;
    const step = { ArrowLeft:-1, ArrowRight:1, ArrowUp:-width, ArrowDown:width }[e.key];
    if (!step) return;
    e.preventDefault();
    const buttons = [...group.children];
    const next = buttons[(buttons.indexOf(tile) + step + buttons.length) % buttons.length];
    next.focus();
    next.click();
  };
  sync();
}
