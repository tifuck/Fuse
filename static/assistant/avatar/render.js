// The same inert illustration runs in the assistant, chat chrome and sandboxed choices.
import { ANIMALS, STYLES, PALETTES, ACCESSORIES, MOTIONS, FAVORITES, NAMES } from './models.js';

export const STATES = ['idle', 'thinking', 'working', 'needs', 'done', 'error', 'sleeping'];
const options = (pairs) => pairs.map(([id, label]) => ({ id, label }));
const ids = (pairs) => pairs.map(([id]) => id);
export const catalog = {
  ids: { styles: STYLES, animals: Object.keys(ANIMALS), palettes: ids(PALETTES), accessories: ids(ACCESSORIES), motions: ids(MOTIONS) },
  animals: Object.entries(ANIMALS).map(([id, a]) => ({ id, label: a.name, color: a.color })),
  palettes: PALETTES.map(([id, label, color]) => ({ id, label, color })),
  accessories: options(ACCESSORIES), motions: options(MOTIONS), states: STATES, favorites: FAVORITES, names: NAMES,
};

// Retain the compact wire format, including the style id on pre-existing profiles.
export function normalize(spec) {
  const s = spec && typeof spec === 'object' && !Array.isArray(spec) ? spec : {};
  const pick = (key, list) => list.includes(s[key]) ? s[key] : list[0];
  const c = catalog.ids;
  const out = { v: 1, style: pick('style', c.styles), animal: pick('animal', c.animals), palette: pick('palette', c.palettes) };
  if (out.palette === 'custom') {
    for (const key of ['body', 'accent']) {
      if (typeof s[key] === 'string' && /^#[\da-f]{6}$/i.test(s[key])) out[key] = s[key].toLowerCase();
    }
  }
  out.accessory = pick('accessory', c.accessories);
  out.motion = pick('motion', c.motions);
  return out;
}

export function colors(spec) {
  const s = normalize(spec);
  const body = s.body || catalog.palettes.find(p => p.id === s.palette).color || ANIMALS[s.animal].color;
  const [r, g, b] = [1, 3, 5].map(i => parseInt(body.slice(i, i + 2), 16));
  const dark = r * .21 + g * .72 + b * .07 < 132;
  return { body, face: dark ? '#fffefa' : '#201d29', accent: s.accent || (r > b ? '#6256dc' : '#ff9748') };
}

export function lookLabel(spec) {
  const s = normalize(spec);
  return ANIMALS[s.animal].name + ' · ' + catalog.palettes.find(p => p.id === s.palette).label;
}

const path = (d, fill = 'currentColor') => `<path d="${d}" fill="${fill}"/>`;
const stroke = (d, w = 4, color = 'var(--face)') => `<path d="${d}" fill="none" stroke="${color}" stroke-width="${w}"/>`;
const dot = (x, y, r, fill) => `<circle cx="${x}" cy="${y}" r="${r}" fill="${fill}"/>`;
const group = (name, content) => `<g class="${name}">${content}</g>`;
const at = (x, y, content) => `<g transform="translate(${x} ${y})">${content}</g>`;
const trim = 'var(--trim)', cream = '#fffaf2', ink = '#231f30', gold = '#ffbe35';
const spark = (x, y) => at(x, y, group('fleck', path('M0-9Q1-1 8 0Q1 1 0 9Q-1 1-8 0Q-1-1 0-9', gold)));
const heart = path('M0 9C-23-5-6-16 0-7C6-16 23-5 0 9Z', '#ff536d');
const happy = stroke('M39 57Q45 44 51 57M69 57Q75 44 81 57', 5.5);
const shut = stroke('M39 56Q45 62 51 56M69 56Q75 62 81 56', 4.5);
const smile = stroke('M55 67Q60 73 65 67', 3, 'var(--mouth)');
const eyes = (dx = 0, dy = 0) => at(dx, dy, stroke('M45 50V60M75 50V60', 10.5));
// Cels share the eye's baseline. The lid cuts across the pupil before the
// pupil is replaced completely by a lash. The opposite eye can lag or wink.
function eyelids(blink) {
  const display = blink === 'digital';
  const half = path(display ? 'M-6 0H6V8H-6Z' : 'M-5 -1H5V5C5 12 -5 12 -5 5Z', 'var(--face)');
  const lash = stroke(display ? 'M-6 2H6' : blink === 'sunny' ? 'M-6 4Q0 -4 6 4' : 'M-6 1Q0 7 6 1', 4);
  const drawings = group('open-eyes', stroke('M0 -5V5', 10.5)) + group('mid-eyes', half) + group('closed-eyes', lash);
  return group('gaze lids-' + blink, at(45, 55, drawings) + at(75, 55, drawings));
}
const wink = stroke('M39 53L50 56L39 59', 4.5) + stroke('M75 50V60', 10.5);
// Arms emerge only to gesture or hold something. A curved, round-ended
// stroke joins each wrist to the body, including the raised wave poses.
function hand(x, y) {
  const shoulder = x < 60 ? 30 : 90;
  const bend = y < 68 ? `${x} 63` : `${shoulder} ${y}`;
  return stroke(`M${shoulder} 68Q${bend} ${x} ${y}`, 13, 'var(--limb)');
}

function restingFace(animal) {
  const nose = path('M55 65Q60 63 65 65Q65 68 60 71Q55 68 55 65Z', 'var(--face)');
  const freckles = path('M26 65a2 2 0 1 0 4 0a2 2 0 1 0-4 0M32 69a2 2 0 1 0 4 0a2 2 0 1 0-4 0M90 65a2 2 0 1 0 4 0a2 2 0 1 0-4 0M84 69a2 2 0 1 0 4 0a2 2 0 1 0-4 0', 'var(--limb)');
  switch (animal) {
    case 'ghost': return stroke('M30 68h5M85 68h5', 5, '#ff92a8') + smile;
    case 'cat': case 'tiger': case 'mouse':
      return nose + stroke('M24 63l8 2M25 71l7-2M96 63l-8 2M95 71l-7-2', 2.4, 'var(--limb)');
    case 'panda': case 'raccoon': return path('M55 69Q60 67 65 69Q65 72 60 75Q55 72 55 69Z', 'var(--ink)');
    case 'fox': case 'bear': case 'pup': case 'lion': return nose;
    case 'frog': return freckles + stroke('M48 69Q60 78 72 69', 3.5);
    case 'axolotl': case 'lizard': return freckles + smile;
    case 'chick': case 'penguin': case 'owl': return path('M53 68Q60 62 67 68L60 75Z', '#ff8c26');
    case 'duck': return stroke('M51 72Q60 70 69 72', 9, '#ff8c26');
    case 'bunny': return nose + stroke('M53 71Q57 76 60 70Q63 76 67 71', 2.5);
    case 'pig': case 'cow': return stroke('M55 72v3M65 72v3', 3.6, 'var(--limb)');
    case 'koala': return stroke('M60 63v8', 11);
    case 'bat': return path('M51 67H58L54 75ZM62 67H69L66 75Z', cream);
    case 'snake': return stroke('M60 68V76L56 80M60 76L64 80', 3, '#e65072');
    case 'robot': return stroke('M55 81h10', 3, 'var(--limb)');
    case 'octopus': return stroke('M60 68v2', 6);
    default: return smile;
  }
}

function wear(item) {
  switch (item) {
    case 'beanie': return path('M30 32Q33 7 56 7Q80 7 86 26Z', trim) + stroke('M30 32L86 26', 9, trim) + dot(53, 8, 6, cream);
    case 'cap': return path('M32 28C28 3 75 2 84 24Z', trim) + stroke('M35 28L96 23', 7, trim) + dot(53, 10, 3, ink);
    case 'crown': return path('M41 31L35 10L51 19L59 4L69 18L82 8L79 28Z', gold) + dot(59, 22, 3, trim) + spark(87, 10);
    case 'bow': return path('M60 85Q30 66 39 96L60 89L81 96Q90 66 60 85Z', trim) + dot(60, 87, 6, gold);
    case 'flower': return at(32, 30, group('daisy', path('M0-7C-10-21-20-6-10 0C-22 9-6 18 0 9C9 20 20 6 10 0C19-10 5-19 0-7Z', cream) + dot(0, 0, 6, gold)));
    case 'party': return path('M38 29L52 6L72 26Z', trim) + stroke('M46 19L59 16', 4, cream) + dot(52, 6, 5, gold);
    case 'headphones': return stroke('M13 57C9 0 111 0 107 57', 6, ink) + stroke('M14 48V65M106 48V65', 17, trim) + group('beats', stroke('M11 56V59M16 52V62M104 52V62M109 56V59', 2.5, cream));
    case 'glasses': return stroke('M59 55A14 14 0 1 1 31 55A14 14 0 1 1 59 55H61A14 14 0 1 1 89 55A14 14 0 1 1 61 55', 3, ink);
    case 'shades': return path('M25 44H95L93 59Q75 82 63 52H57Q45 82 27 59Z', ink) + stroke('M38 56L44 50M72 56L78 50', 3, cream);
    case 'scarf': return path('M76 86L101 99L92 110L69 89Z', trim) + stroke('M30 86Q60 99 90 86', 12, trim) + stroke('M78 91L81 97M85 89L88 95', 2, cream);
    default: return '';
  }
}

// Each performance has a different set of drawings, not a transform of the
// neutral pose. Holds are intentional; moving props run between these cels.
const cels = (...poses) => poses.map((pose, i) => group('cel f' + i, pose)).join('');
const wave = cels(
  eyes(2, -1) + hand(100, 64),
  happy + smile + hand(101, 39) + stroke('M106 26L110 20', 3, trim),
  happy + smile + hand(111, 49) + stroke('M109 34L116 31', 3, trim),
  wink + smile + hand(101, 42),
);
const book = path('M28 74Q47 70 60 79Q73 70 92 74V98Q74 94 60 103Q47 94 28 98Z', trim) + stroke('M31 74Q48 70 60 79Q72 70 89 74M60 80V100', 3, cream);
const orb = dot(0, 0, 9, trim) + stroke('M-5-2L-2-5', 2.5, cream);
function routine(trick) {
  switch (trick) {
    case 'book': return book + hand(28, 86) + hand(92, 86) + cels(eyes(-4, 6), eyes(4, 6), eyes(3, 6) + path('M60 79L78 65V89L60 100Z', cream), eyes(-3, 6) + path('M60 79L46 66V90L60 100Z', cream));
    case 'nap': return shut + dot(60, 69, 3, 'var(--mouth)') + group('float-away', stroke('M92 24H103L92 35H103M104 10H112L104 18H112', 3, trim));
    case 'bubble': return eyes(5, -3) + dot(62, 68, 4, 'var(--face)') + group('bubbles', stroke('M86 68A8 8 0 1 0 102 68A8 8 0 1 0 86 68M97 44A5 5 0 1 0 107 44A5 5 0 1 0 97 44', 2.5, '#65c6fc') + dot(91, 64, 2, cream));
    case 'scan': return cels(eyes(-6), wink, eyes(5), happy) + group('scan-line', stroke('M26 37H94', 3, cream));
    case 'sniff': return cels(eyes(4, 4), shut, eyes(2, 4), happy) + group('sniff', stroke('M84 79L80 68', 4, '#32845b') + at(48, 34, wear('flower')) + hand(84, 83));
    case 'peck': return cels(eyes(0, 4), shut + path('M53 66H67L60 79Z', gold), eyes(1, 5), happy) + group('crumbs', dot(52, 88, 3, gold) + dot(65, 86, 3, gold));
    case 'yarn': return group('yarn', orb + stroke('M-7 0Q1 4 7-1M-3 7Q1-2 7-4', 1.8, cream)) + cels(eyes(-5, 5) + hand(31, 82), eyes(4, 4) + hand(46, 85), eyes(6, 5) + hand(85, 84), happy + hand(72, 84));
    case 'ball': return group('toss', orb) + cels(eyes(-6, -3) + hand(17, 67), eyes(0, -7) + hand(20, 54) + hand(99, 61), eyes(6, -4) + hand(103, 63), happy + hand(101, 78));
    case 'firefly': return group('firefly', spark(0, 0)) + cels(eyes(-7, -4), eyes(0, -7), eyes(7, -3), wink + smile) + hand(99, 63);
    case 'slide': return cels(eyes(-6), eyes(6), happy, wink) + hand(13, 62) + hand(107, 62) + group('skid', stroke('M5 93H19M9 99H23', 3, trim));
    case 'hop': return cels(eyes(0, 5), happy + hand(13, 42) + hand(107, 42), happy + smile + hand(15, 49) + hand(105, 49), shut);
  }
}

function performance(state, animal, id) {
  if (state === 'sleeping') return routine('nap');
  if (state === 'working') return eyes(0, 2) + path('M27 74H93L88 102H32Z', '#343448') + stroke('M30 102H90', 4, '#86889d') + stroke('M54 84L58 87L54 90M62 90H67', 2, cream) + group('key-a', hand(28, 81)) + group('key-b', hand(92, 85));
  if (state === 'thinking') return eyes(3, -2) + stroke('M58 68h6', 3, 'var(--mouth)') + [0, 1, 2].map(i => group('thought t' + i, dot(89 + i * 10, 27 - i * 6, 3 + i, trim))).join('');
  if (state === 'needs') return group('hello', wave) + dot(108, 12, 10, gold) + stroke('M108 6V13M108 17h.1', 3, ink);
  if (state === 'done') return happy + smile + hand(13, 44) + hand(107, 44) + spark(12, 21) + spark(98, 14) + spark(111, 74);
  if (state === 'error') return stroke('M37 53L51 48M69 48L83 53', 4) + stroke('M54 69Q60 64 66 69', 3.5, 'var(--mouth)') + dot(45, 59, 4, 'var(--face)') + dot(75, 59, 4, 'var(--face)') + group('sweat', path('M103 28Q88 47 103 47Q116 47 103 28', '#6cbfff'));
  return group('rest', eyelids(animal.blink) + restingFace(id)) + group('show', routine(animal.trick)) + group('greeting', wave);
}

let counter = 0;
export function render(spec, state, opts = {}) {
  const s = normalize(spec), a = ANIMALS[s.animal];
  const st = STATES.includes(state) ? state : 'idle';
  const id = 'pk' + (String(opts.uid ?? 'a' + (++counter)).replace(/[^A-Za-z0-9_-]/g, '') || 'a');
  const { body, accent, face } = colors(s);
  const pose = performance(st, a, s.animal);
  const pet = group('affection', (st === 'idle' ? happy + smile + hand(47, 83) + hand(73, 83) + at(60, 80, heart) : '') + group('float-away', at(21, 22, heart)));
  const mask = ['robot', 'raccoon', 'panda'].includes(s.animal);
  const clip = a.marks ? `<defs><clipPath id="${id}">${path(a.body)}</clipPath></defs>` : '';
  const marks = a.marks ? `<g clip-path="url(#${id})">${path(a.marks, mask ? '#181731bc' : '#ffffff60')}</g>` : '';
  const coat = `<path class="silhouette" d="${a.body}" fill="${body}" stroke="color-mix(in srgb,var(--ink) 15%,transparent)"/>` + marks;
  const parts = a.parts ? group('parts', path(a.parts, 'var(--limb)')) : '';
  const collar = s.accessory === 'bow' || s.accessory === 'scarf';
  const item = wear(s.accessory);
  const art = group('head', parts + coat + (collar ? item + pose : pose + item) + pet);
  const vars = `--blink:${a.period}s;--ink:${face};--mouth:${s.animal === 'robot' ? cream : face};--face:${mask ? cream : face};--trim:${accent};--limb:color-mix(in srgb,${body} 81%,${face})`;
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120" class="av av-${s.style} st-${st} mo-${s.motion}" aria-hidden="true" style="${vars}" stroke-linecap="round" stroke-linejoin="round">` +
    clip + group(`actor kind-${s.animal} trick-${a.trick}`, art) + '</svg>';
}
