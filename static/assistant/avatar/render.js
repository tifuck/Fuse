// The same inert illustration runs in the assistant, chat chrome and sandboxed choices.
import { path, stroke, dot, group, at } from './drawing.js';
import { ANIMALS, VANGUARD, STYLES, PALETTES, ACCESSORIES, MOTIONS, FAVORITES, NAMES } from './models.js';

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
  const model = ANIMALS[s.animal];
  const body = s.body || catalog.palettes.find(p => p.id === s.palette).color || model.color;
  const [r, g, b] = [1, 3, 5].map(i => parseInt(body.slice(i, i + 2), 16));
  const dark = r * .21 + g * .72 + b * .07 < 132;
  return { body, face: dark ? '#fffefa' : '#201d29', accent: s.accent || model.accent || (r > b ? '#6256dc' : '#ff9748') };
}

export function lookLabel(spec) {
  const s = normalize(spec);
  return ANIMALS[s.animal].name + ' · ' + catalog.palettes.find(p => p.id === s.palette).label;
}

const trim = 'var(--trim)', cream = '#fffaf2', ink = '#231f30', gold = '#ffbe35';
const spark = (x, y) => at(x, y, group('fleck', path('M0-9Q1-1 8 0Q1 1 0 9Q-1 1-8 0Q-1-1 0-9', gold)));
const heart = path('M0 9C-23-5-6-16 0-7C6-16 23-5 0 9Z', '#ff536d');
const happy = stroke('M39 57Q45 44 51 57M69 57Q75 44 81 57', 5.5);
const smile = stroke('M55 67Q60 73 65 67', 3, 'var(--mouth)');

// Cels share the eye's baseline. The lid cuts across the pupil before the
// pupil is replaced completely by a lash. The opposite eye can lag or wink.
function eyelids(blink, eyes) {
  if (eyes) return group('gaze lids-' + blink, eyes);
  const display = blink === 'digital';
  const half = path(display ? 'M-6 0H6V8H-6Z' : 'M-5 -1H5V5C5 12 -5 12 -5 5Z', 'var(--face)');
  const lash = stroke(display ? 'M-6 2H6' : blink === 'sunny' ? 'M-6 4Q0 -4 6 4' : 'M-6 1Q0 7 6 1', 4);
  const drawings = group('open-eyes', stroke('M0 -5V5', 10.5)) + group('mid-eyes', half) + group('closed-eyes', lash);
  return group('gaze lids-' + blink, at(45, 55, drawings) + at(75, 55, drawings));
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

// Props are independent of the face. A trick never replaces the character's
// eyes, markings or expression with a generic set of poses.
const orb = dot(0, 0, 8, trim) + stroke('M-4-2L-2-4', 2, cream);
const sleep = group('sleep-z', stroke('M92 24H101L92 34H101', 3, trim)) +
  group('sleep-z small', stroke('M105 10H112L105 18H112', 2.5, trim));
function routine(trick) {
  switch (trick) {
    case 'book': return group('book', path('M28 80Q47 75 60 84Q73 75 92 80V101Q74 97 60 106Q47 97 28 101Z', trim) +
      stroke('M31 80Q48 75 60 84Q72 75 89 80M60 84V104', 3, cream) +
      group('page', path('M60 84Q71 77 86 78L86 98Q72 97 60 104Z', cream)));
    case 'nap': return sleep;
    case 'bubble': return group('bubble', stroke('M0-8A8 8 0 1 0 0 8A8 8 0 1 0 0-8', 2.5, '#65c6fc') + dot(-3, -3, 2, cream)) +
      group('bubble small', stroke('M0-4A4 4 0 1 0 0 4A4 4 0 1 0 0-4', 2, '#65c6fc'));
    case 'scan': return group('scan-line', stroke('M30 37H90', 2.5, '#8df8ef') + dot(90, 37, 2.5, cream));
    case 'sniff': return group('sniff', stroke('M95 102Q98 87 86 83', 3, '#39a774') + at(55, 49, wear('flower')));
    case 'peck': return group('crumbs', dot(46, 100, 3, gold) + dot(56, 103, 2, gold) + dot(67, 99, 3, gold));
    case 'yarn': return group('yarn', orb + stroke('M-6 0Q1 4 7-1M-3 7Q1-2 7-4', 1.8, cream));
    case 'ball': return group('toss', orb);
    case 'firefly': return group('firefly', spark(0, 0));
    case 'slide': return group('skid', stroke('M6 93H19M12 99H25', 3, trim));
    case 'hop': return group('dust', stroke('M18 98l-7 2M26 104l-4 5M102 98l7 2M94 104l4 5', 3, trim));
  }
}

// A tiny terminal types a line, commits it and starts the next one. The
// indicators live outside the head so a head turn can't rotate the text.
const terminal = path('M35 86H85Q90 86 90 91V105Q90 110 85 110H35Q30 110 30 105V91Q30 86 35 86Z', '#262639') +
  stroke('M39 93L44 98L39 103', 3, cream) + group('code', stroke('M52 98H73', 3.5, '#7fefce')) +
  group('caret', stroke('M53 93V103', 2.5, cream));
const signals = {
  working: terminal,
  thinking: [0, 1, 2].map(i => group('thought t' + i, dot(90 + i * 10, 26 - i * 6, 3 + i, trim))).join(''),
  needs: dot(107, 14, 12, '#ffdc75') + stroke('M103 11C103 5 113 6 111 12Q110 14 107 15V16M107 21h.1', 3, ink),
  error: dot(107, 14, 12, '#ff9978') + stroke('M107 7v8M107 21h.1', 3.6, ink),
  done: spark(13, 21) + spark(98, 14) + spark(108, 84),
  sleeping: sleep,
};

const insignia = (color, mark) => path('M93 8L100 2H116V19L108 27H93Z', '#0b101a') +
  path('M95 9L101 4H114V18L107 25H95Z', color) + stroke(mark, 3, '#090e17');
const combatSignals = {
  working: terminal,
  thinking: [0, 1, 2].map(i => at(91 + i * 9, 14 - i * 2,
    group('thought t' + i, path('M0 0H6L2 11H-4Z', trim)))).join(''),
  needs: insignia('#ffbd48', 'M101 11L103 9H108L109 12L105 15V16M105 20h.1'),
  done: insignia('#78f5cc', 'M99 14L103 18L111 10'),
  error: insignia('#ff5546', 'M105 8V15M105 20h.1'),
  sleeping: group('eclipse', path('M107 4A11 11 0 1 0 117 19Q101 21 107 4Z', '#a9bff8')),
};
const flare = group('affection', path('M44 55L71 53L76 49L77 53L112 55L78 57L74 61L73 57Z', trim) +
  path('M58 55L75 54L95 55L75 56Z', cream));
const charge = group('cheer', path('M18 39L4 51V71L8 74V53ZM102 39L116 51V71L112 74V53Z', trim));

let counter = 0;
export function render(spec, state, opts = {}) {
  const s = normalize(spec), a = ANIMALS[s.animal];
  const st = STATES.includes(state) ? state : 'idle';
  const id = 'pk' + (String(opts.uid ?? 'a' + (++counter)).replace(/[^A-Za-z0-9_-]/g, '') || 'a');
  const { body, accent, face } = colors(s);
  const combat = VANGUARD[s.animal];
  const pose = group('rest', group('av-focus', eyelids(a.blink, a.eyes)) + group('features', a.features ?? restingFace(s.animal)));
  const pet = combat ? a.response || (flare + charge) :
    group('affection', at(21, 23, heart)) + group('cheer', spark(12, 35) + spark(100, 22)) + group('delight', happy);
  const mask = ['robot', 'raccoon', 'panda'].includes(s.animal);
  const clip = a.marks ? `<defs><clipPath id="${id}">${path(a.body)}</clipPath></defs>` : '';
  const marks = a.marks ? `<g clip-path="url(#${id})">${path(a.marks, mask ? '#181731bc' : '#ffffff60')}</g>` : '';
  const coat = `<path class="silhouette" d="${a.body}" fill="${body}" stroke="color-mix(in srgb,var(--ink) 15%,transparent)"/>` + marks;
  const parts = a.parts ? group('parts', path(a.parts, 'var(--limb)')) : '';
  const collar = s.accessory === 'bow' || s.accessory === 'scarf';
  const lowBrow = ['lizard', 'bat', 'bunny', 'axolotl', 'mouse', 'owl', 'frog', 'turtle'].includes(s.animal);
  const worn = wear(s.accessory);
  const item = worn && group('wear-' + s.accessory, lowBrow && ['cap', 'beanie', 'party', 'crown'].includes(s.accessory)
    ? at(0, 8, worn) : worn);
  const { behind = '', detail = '' } = a.layers ? a.layers(id) : a;
  const art = group('head', parts + behind + coat + detail + (collar ? item + pose : pose + item) + pet);
  const show = opts.live || st === 'idle' ? group('performance', group('show', a.prop || routine(a.trick))) : '';
  const states = Object.entries(combat ? combatSignals : signals).filter(([key]) => opts.live || key === st)
    .map(([key, content]) => group('signal cue-' + key, a.signals?.[key] || content)).join('');
  const vars = `--blink:${a.period}s;--cycle:${12 + a.period * 2}s;--body:${body};--ink:${face};--mouth:${s.animal === 'robot' ? cream : face};--face:${mask ? cream : face};--trim:${accent};--limb:color-mix(in srgb,${body} 81%,${face})`;
  return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120" class="av av-${s.style} st-${st} mo-${s.motion}${combat ? ' vanguard' : ''}" aria-hidden="true" style="${vars}" stroke-linecap="round" stroke-linejoin="round">` +
    clip + group(`actor kind-${s.animal} trick-${a.trick}${s.accessory === 'shades' ? ' with-shades' : ''}`, art) + show + states + '</svg>';
}
