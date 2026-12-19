// Avatar renderer: render(spec, state, {uid}) -> SVG string. No dependencies,
// no DOM. Storybook uses freehand paths and shares the grid models' colours.
import { STYLES, MOTIONS, ANIMALS, ACCESSORIES, OVERLAYS, PALETTES, FAVORITES, NAMES } from './models.js';

export const STATES = ['idle', 'thinking', 'working', 'needs', 'done', 'error', 'sleeping'];

const ids = (list) => list.map((item) => item[0]);
const IDS = {
  styles: ids(STYLES), animals: Object.keys(ANIMALS), palettes: ids(PALETTES),
  accessories: ids(ACCESSORIES), motions: ids(MOTIONS),
};
const title = (id) => id[0].toUpperCase() + id.slice(1);

export const catalog = {
  ids: IDS,
  styles: STYLES.map(([id, label]) => ({ id, label })),
  animals: IDS.animals.map((id) => ({ id, label: title(id) })),
  palettes: PALETTES.map(([id, label, c]) => ({ id, label, colors: c && { body: c[0], secondary: c[1], inner: c[2], accent: c[3] } })),
  accessories: ACCESSORIES.map(([id, label]) => ({ id, label })),
  motions: MOTIONS.map(([id, label]) => ({ id, label })),
  states: STATES, favorites: FAVORITES, names: NAMES,
};

const HEX = /^#[0-9a-f]{6}$/;
const DEFAULTS = { v: 1, style: 'dot', animal: 'cat', palette: IDS.palettes[0], accessory: 'none', motion: 'lively' };

export function normalize(spec) {
  if (!spec || typeof spec !== 'object' || Array.isArray(spec)) return { ...DEFAULTS };
  const pick = (key, list) => (typeof spec[key] === 'string' && list.includes(spec[key]) ? spec[key] : DEFAULTS[key]);
  const out = { v: 1, style: pick('style', IDS.styles), animal: pick('animal', IDS.animals), palette: pick('palette', IDS.palettes) };
  if (out.palette === 'custom') {
    for (const key of ['body', 'accent']) {
      const value = typeof spec[key] === 'string' ? spec[key].toLowerCase() : '';
      if (HEX.test(value)) out[key] = value;
    }
  }
  out.accessory = pick('accessory', IDS.accessories);
  out.motion = pick('motion', IDS.motions);
  return out;
}

// colours
const NEED = '#ffb347', ERR = '#ff6b6b', OK = '#6fe3b0', INK = '#24212b', K = '#121212', ACCENT = '#7ee6ff';
const isHex = (c) => /^#[0-9a-f]{6}$/i.test(c);
const rgb = (c) => [1, 3, 5].map((i) => parseInt(c.slice(i, i + 2), 16));
function mix(c, to, t) {
  if (!isHex(c)) return 'color-mix(in srgb,' + c + ' ' + Math.round(100 - t * 100) + '%,#808080)';
  const a = rgb(c), b = rgb(to);
  return '#' + a.map((v, i) => Math.round(v + (b[i] - v) * t).toString(16).padStart(2, '0')).join('');
}
const sat = (c) => { const v = rgb(c); return 1 - Math.min(...v) / Math.max(1, ...v); };
const lum = (c) => { if (!isHex(c)) return -1; const [r, g, b] = rgb(c); return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255; };
const paint = (c, prop = 'fill') => (c.includes('(') ? 'style="' + prop + ':' + c + '"' : prop + '="' + c + '"');
const f = (n) => Math.round(n * 100) / 100;

function colours(spec, model, solid) {
  const c = model.c, preset = PALETTES.find((p) => p[0] === spec.palette)[2];
  let X, S, I, A = ACCENT;
  if (preset) [X, S, I, A] = preset;
  else if (spec.palette === 'custom') {
    X = spec.body || c[0]; A = spec.accent || ACCENT;
    S = mix(X, '#000000', 0.28); I = mix(X, '#ffffff', 0.62);
  } else [X, S, I] = c;
  if (solid && !isHex(X)) X = '#f4f4f8';
  return {
    nat: !preset && spec.palette !== 'custom', X, S, I, A, d: mix(X, '#000000', 0.3), N: c[3] || '#2b2a33', F: c[4] || '#ff9a3d', B: c[5] || '#ffb347',
    1: A, 2: mix(A, '#000000', 0.3), 3: '#ffffff', 4: '#ffcf4d', 5: ERR, 6: '#ff9fc0', 7: '#2b2a33',
  };
}

// layout: the animal grid plus the accessory overlay, as a cell map
function layout(model, acc) {
  const cells = new Map(), key = (c, r) => c + ',' + r;
  const get = (c, r) => cells.get(key(c, r));
  const g = model.g, H = g.length, W = g[0].length, mid = W >> 1;
  g.forEach((row, r) => { for (let c = 0; c < W; c++) if (row[c] !== '.') cells.set(key(c, r), row[c]); });
  const [L, R, er] = model.e;
  for (const ex of [L, R]) for (let i = 0; i < 4; i++) cells.set(key(ex + (i & 1), er + (i >> 1)), 'E');
  const put = (c, r, v) => { if (get(c, r) !== 'E') cells.set(key(c, r), v); };
  const colAt = (c) => { for (let r = 0; r < H; r++) if (g[r][c] !== '.') return r; return 0; };
  const filled = (r) => { const cols = []; for (let c = 0; c < W; c++) if (get(c, r)) cols.push(c); return cols; };
  const a = model.a || {};
  const top = a.t || [mid, colAt(mid)];
  const neck = a.n || [mid, H - 1];
  const side = a.s || [mid - 3, top[1]];
  // Sample the fur before adding frames, hats or other parts over it.
  const eyes = [L, R].map((x) => {
    const count = {};
    for (let i = -1; i < 3; i++) for (let j = -1; j < 3; j++) {
      const v = get(x + i, er + j);
      if (v && v !== 'E') count[v] = (count[v] || 0) + 1;
    }
    const code = Object.keys(count).sort((p, q) => count[q] - count[p])[0] || 'X';
    return { x, y: er, code: acc === 'shades' ? '7' : acc === 'glasses' ? '3' : code };
  });
  for (const x of [L - 1, R + 2]) {
    if (get(x, er + 2) === 'X' && get(x, er + 3) !== 'I') put(x, er + 2, '6');
  }
  let ear;
  const o = OVERLAYS[acc];
  if (o) {
    const [ac, ar] = o.at === 't' ? top : o.at === 'n' ? neck : side;
    const h = o.g.length, w = o.g[0].length;
    o.g.forEach((row, i) => { for (let j = 0; j < w; j++) if (row[j] !== '.') put(ac - (w >> 1) + j, ar + o.dy - (h - 1) + i, row[j]); });
  } else if (acc === 'glasses' || acc === 'shades') {
    for (const ex of [L, R]) for (let i = -1; i < 3; i++) for (let j = -1; j < 3; j++) {
      const edge = i === -1 || i === 2 || j === -1 || j === 2, corner = (i === -1 || i === 2) && (j === -1 || j === 2);
      if (edge && (!corner || (acc === 'shades' && j === -1))) put(ex + i, er + j, '7');
    }
    for (let c = L + 3; c < R - 1; c++) put(c, er, '7');
  } else if (acc === 'headphones') {
    const row = filled(er), l = row[0], rr = row[row.length - 1], tr = top[1] - 1;
    ear = [rr, er + 1];
    for (let r = er; r < er + 3; r++) { put(l - 1, r, '1'); put(l, r, '1'); put(rr, r, '1'); put(rr + 1, r, '1'); }
    for (let r = tr + 1; r < er; r++) { put(l - 1, r, '7'); put(rr + 1, r, '7'); }
    for (let c = l; c <= rr; c++) put(c, tr, '7');
  } else if (acc === 'scarf') {
    const [nc, nr] = neck;
    for (const c of filled(nr)) put(c, nr, c % 3 ? '1' : '2');
    put(nc - 2, nr, '2');
  }
  let minC = 1e9, maxC = -1e9, minR = 1e9, maxR = -1e9;
  for (const k of cells.keys()) {
    const [c, r] = k.split(',').map(Number);
    minC = Math.min(minC, c); maxC = Math.max(maxC, c); minR = Math.min(minR, r); maxR = Math.max(maxR, r);
  }
  if (acc === 'scarf') maxR = Math.max(maxR, neck[1] + 2);
  if (acc === 'cap') minR = Math.min(minR, top[1] - 5);
  return { cells, get, minC, maxC, minR, maxR, eyes, model, acc, top, side, neck, ear };
}

// state art: 4x4 eye bitmaps and 2-row mouth bitmaps, half a cell per pixel
const EYE = {
  idle: ['.kk.', 'kwkk', 'kkkk', '.kk.'], thinking: ['.kkk', '.kwk', '.kkk', '..k.'],
  working: ['....', 'kkkk', 'kkwk', '.kk.'], needs: ['kkkk', 'kkwk', 'kkkk', 'kkkk'],
  done: ['....', '.kk.', 'k..k', '....'], error: ['k..k', '.kk.', '.kk.', 'k..k'], sleeping: ['....', '....', 'kkkk', '....'],
};
const MOUTH = {
  idle: ['k..k', '.kk.'], thinking: ['....', '.kk.'], working: ['....', 'kkkk'], needs: ['.kk.', '.kk.'],
  done: ['kkkk', '.kk.'], error: ['.kk.', 'k..k'], sleeping: ['....', '.kk.'],
};
const stretch = (rows, n) => rows.map((row) => row[0] + row[1].repeat(n - 2) + row[3]);

function inks(surround, A, st) {
  const L = lum(surround);
  let ink = L < 0 ? A : L < 0.45 ? (lum(A) < 0.35 ? '#ffffff' : A) : INK;
  if (st === 'error') ink = ERR;
  return { bg: L < 0 ? null : surround, ink, hl: lum(ink) > .65 ? INK : '#ffffff' };
}

// one path per colour of merged horizontal runs; cells -> colour via pick
function runs(Lo, pick, x0, y0, cs) {
  const byColour = new Map();
  for (let r = Lo.minR; r <= Lo.maxR; r++) {
    let start = 0, cur = null;
    for (let c = Lo.minC; c <= Lo.maxC + 1; c++) {
      const v = Lo.get(c, r), col = v && c <= Lo.maxC ? pick(v, c, r) : null;
      if (col !== cur) {
        if (cur) byColour.set(cur, (byColour.get(cur) || '') + 'M' + f(x0 + start * cs) + ' ' + f(y0 + r * cs) + 'h' + f((c - start) * cs) + 'v' + f(cs) + 'h' + f(-(c - start) * cs) + 'z');
        cur = col; start = c;
      }
    }
  }
  return byColour;
}
const pathsOf = (byColour, extra = '') => [...byColour].map(([col, d]) => '<path ' + paint(col) + extra + ' d="' + d + '"/>').join('');

// a bitmap of half-cell pixels at (x, y) with pixel size px; inks: char -> colour
function bitmap(rows, x, y, px, inks) {
  const byColour = new Map();
  rows.forEach((row, j) => {
    for (let i = 0; i < row.length; i++) {
      const col = inks[row[i]];
      if (!col) continue;
      let n = 1;
      while (i + n < row.length && inks[row[i + n]] === col) n++;
      byColour.set(col, (byColour.get(col) || '') + 'M' + f(x + i * px) + ' ' + f(y + j * px) + 'h' + f(n * px) + 'v' + f(px) + 'h' + f(-n * px) + 'z');
      i += n - 1;
    }
  });
  return pathsOf(byColour);
}

function face(Lo, st, P, x0, y0, cs) {
  const m = Lo.model.m;
  let out = '<g class="eyes">';
  for (const eye of Lo.eyes) {
    const ink = inks(P[eye.code], P.A, st);
    out += bitmap(EYE[st], x0 + eye.x * cs, y0 + eye.y * cs, cs / 2, { k: ink.ink, w: ink.hl });
  }
  out += '</g>';
  if (m) {
    const w = m[2] || 2, code = Lo.get(Math.floor(m[0]), Math.floor(m[1])) || 'X';
    const ink = inks(P[code] || P.X, P.A, st);
    out += bitmap(stretch(MOUTH[st], w * 2), x0 + (m[0] - w / 2) * cs, y0 + (m[1] - 0.5) * cs, cs / 2, { k: st === 'error' ? ERR : ink.ink === ERR ? INK : ink.ink });
  }
  return out;
}

// the character fits a box centred on (CX, CY) that leaves the top-right
// corner free for the state extras (fx)
const CX = 56, CY = 66, BW = 96, BH = 98;
function fit(Lo, pad, extraW = 0, extraH = 0) {
  const w = Lo.maxC - Lo.minC + 1 + pad, h = Lo.maxR - Lo.minR + 1 + pad;
  const cs = Math.min(6.6, BW / (w + extraW), BH / (h + extraH));
  return { cs, x0: CX - (Lo.minC + Lo.maxC + 1) / 2 * cs, y0: CY - (Lo.minR + Lo.maxR + 1) / 2 * cs };
}

// a darker rim under light silhouettes so they read on light backgrounds
function rim(Lo, P, x0, y0, cs) {
  const l = lum(P.X);
  if (l < 0.72) return '';
  return '<path fill="none" ' + paint(mix(P.X, '#000000', 0.38), 'stroke') + ' stroke-width="' + f(cs * 0.36) + '" stroke-linejoin="round" d="' + runs(Lo, () => 'k', x0, y0, cs).get('k') + '"/>';
}

function cellColour(Lo, P) {
  return (v, c) => {
    if (v !== 'E') return P[v];
    const eye = c < Lo.model.e[1] ? Lo.eyes[0] : Lo.eyes[1];
    return inks(P[eye.code], P.A).bg;
  };
}


// Keep animated details on the front plane, including the cube's skewed face.
const wear = (name, art) => `<g class="wear-${name}">${art}</g>`;
const propeller = `<path d="M0 0v8" stroke="#302239" stroke-width="3"/>
  <g transform="scale(1 .32)"><g class="rotor" stroke="#302239" stroke-width="2">
    <path fill="#ff697f" d="M0 0C-25-21-29 19 0 0Z"/><path fill="#ffd052" d="M0 0C25 21 29-19 0 0Z"/>
  </g></g><circle r="3.4" fill="#ffd052" stroke="#302239" stroke-width="2"/>`;
const glint = '<path class="glint" fill="#fff" d="M0-6L1-1 6 0 1 1 0 6-1 1-6 0-1-1Z"/>';
const at = (x, y, size, art) => `<g transform="translate(${f(x)} ${f(y)}) scale(${f(size)})">${art}</g>`;
function gridDetail(Lo, P, x0, y0, cs) {
  const place = ([x, y], dx, dy, art) => at(x0 + (x + .5 + dx) * cs, y0 + (y + .5 + dy) * cs, cs / 6, art);
  switch (Lo.acc) {
    case 'cap': return place(Lo.top, -1, -3.9, propeller);
    case 'crown': return place(Lo.top, 2, -2, glint);
    case 'flower': return place(Lo.side, 0, -1, wear('flower', '<circle r="5" fill="#ffcf4d"/>'));
    case 'beanie': case 'party': return place(Lo.top, 0, Lo.acc === 'party' ? -5 : -3,
      wear('pom', '<circle r="5.5" fill="#fff6df" stroke="#302239" stroke-width="1.5"/>'));
    case 'scarf': return place(Lo.neck, -2, 0, wear('scarf', `<path fill="${P.A}" d="M-6 0H6V15H-6Z"/><path fill="${P[2]}" d="M-6 6H6V10H-6Z"/>`));
    case 'bow': return place(Lo.neck, 0, 0, wear('bow', `<path fill="${P[2]}" d="M-5-5H5V5H-5Z"/>`));
    case 'glasses': case 'shades': return place([Lo.eyes[1].x, Lo.model.e[2]], 1.5, -1, glint);
    case 'headphones': return place(Lo.ear, .5, 0, wear('beat', '<path stroke="#302239" stroke-width="2" d="M-3-2v4M0-5V5M3-3v6"/>'));
    default: return '';
  }
}

function bit(Lo, st, P, outline) {
  let { cs, x0, y0 } = fit(Lo, outline ? 3 : 0);
  let out = '';
  if (outline) {
    x0 -= cs / 2; y0 -= cs / 2;
    const mask = new Map();
    for (const k of Lo.cells.keys()) {
      const [c, r] = k.split(',').map(Number);
      for (const [dc, dr] of [[0, 0], [1, 0], [-1, 0], [0, 1], [0, -1]]) mask.set((c + dc) + ',' + (r + dr), 1);
    }
    const M = { minC: Lo.minC - 1, maxC: Lo.maxC + 1, minR: Lo.minR - 1, maxR: Lo.maxR + 1, get: (c, r) => mask.get(c + ',' + r) };
    const d = runs(M, () => K, x0, y0, cs).get(K);
    out += '<path fill="' + K + '" transform="translate(' + f(cs * 0.75) + ' ' + f(cs * 0.75) + ')" d="' + d + '"/><path fill="' + K + '" d="' + d + '"/>';
  }
  else out += rim(Lo, P, x0, y0, cs);
  out += pathsOf(runs(Lo, cellColour(Lo, P), x0, y0, cs));
  return '<g class="spr" shape-rendering="crispEdges">' + out + face(Lo, st, P, x0, y0, cs) + '</g>' + gridDetail(Lo, P, x0, y0, cs);
}

// dot: a round dot per cell (zero-length round-capped strokes), halftone on
// the bottom edge, eyes and mouth as accent dots; four shimmer groups
function dot(Lo, st, P) {
  const { cs, x0, y0 } = fit(Lo, 0);
  const a = st === 'needs' ? NEED : st === 'error' ? ERR : st === 'done' ? OK : 'color-mix(in srgb,' + P.A + ' 70%,currentColor)';
  const m = Lo.model.m, mw = m ? m[2] || 2 : 0, skip = new Set();
  if (m) for (let c = Math.round(m[0] - mw / 2); c < m[0] + mw / 2; c++) skip.add(c + ',' + Math.floor(m[1]));
  const groups = new Map(), under = new Map(), r0 = cs * 0.41, low = Lo.minR + (Lo.maxR - Lo.minR) * 0.6;
  const add = (map, col, r, g, x, y) => {
    const k = col + '|' + f(r * 2) + '|' + g;
    map.set(k, (map.get(k) || '') + 'M' + f(x) + ' ' + f(y) + 'h0');
  };
  const toTheme = (c, k) => 'color-mix(in srgb,' + c + ' ' + k + '%,currentColor)';
  const body = P.nat && !Lo.model.keep ? 'currentColor' : lum(P.X) >= 0 && lum(P.X) < 0.55 ? toTheme(P.X, 60) : P.X;
  const tone = (v) => {
    if (v === 'X') return [body, 1];
    const col = P[v], l = lum(col);
    if (l >= 0 && l < 0.3) return ['color-mix(in srgb,currentColor 38%,transparent)', 1];
    if (l > 0.8 && sat(col) < 0.12 && body === 'currentColor') return ['currentColor', 0.66];
    return [l >= 0 && l < 0.45 ? toTheme(col, 60) : col, 1];
  };
  for (const [k, v] of Lo.cells) {
    if (v === 'E' || skip.has(k)) continue;
    const [c, r] = k.split(',').map(Number);
    const edge = r > low && !Lo.get(c, r + 1) && v !== 'F';
    const [col, k2] = tone(v), rad = (edge ? r0 * 0.66 : r0) * k2, g = (c * 3 + r * 5) % 4, x = x0 + (c + 0.5) * cs, y = y0 + (r + 0.5) * cs;
    add(groups, col, rad, g, x, y);
    if (lum(col) > 0.72) add(under, mix(col, '#000000', 0.34), rad + cs * 0.09, g, x, y);
  }
  let out = '';
  for (const map of [under, groups]) for (const [k, d] of map) {
    const [col, w, g] = k.split('|');
    out += '<path class="dt d' + g + '" ' + paint(col, 'stroke') + ' stroke-width="' + w + '" stroke-linecap="round" d="' + d + '"/>';
  }
  const s = cs / 6.4, X = (x) => x0 + (x + 0.5) * cs, Y = (y) => y0 + (y + 0.5) * cs;
  let eo = '';
  for (const eye of Lo.eyes) {
    const ex = eye.x, y = eye.y, cx = ex + 0.5, pts = [];
    if (Lo.acc === 'shades') out += `<circle cx="${f(X(cx))}" cy="${f(Y(y + .5))}" r="${f(cs * 1.65)}" fill="${INK}"/>`;
    if (st === 'done') pts.push([ex, y + 0.5, 2.6], [cx, y - 0.3, 2.6], [ex + 1, y + 0.5, 2.6]);
    else if (st === 'sleeping') pts.push([ex, y + 0.8, 2], [cx, y + 0.95, 2], [ex + 1, y + 0.8, 2]);
    else if (st === 'error') pts.push([ex, y, 2.2], [ex + 1, y + 1, 2.2], [ex + 1, y, 2.2], [ex, y + 1, 2.2]);
    else if (st === 'thinking') pts.push([ex + 0.8, y + 0.1, 3.6]);
    else if (st === 'working') pts.push([cx, y + 0.6, 3.4], [ex, y - 0.1, 1.6], [ex + 1, y - 0.1, 1.6]);
    else pts.push([cx, y + 0.5, st === 'needs' ? 6 : 5]);
    for (const [x, yy, r] of pts) eo += '<circle cx="' + f(X(x)) + '" cy="' + f(Y(yy)) + '" r="' + f(r * s) + '" ' + paint(a) + '/>';
  }
  let mo = '';
  if (m) {
    const rows = stretch(MOUTH[st], mw * 2), px = cs / 2, d = [];
    rows.forEach((row, j) => { for (let i = 0; i < row.length; i++) if (row[i] === 'k') d.push('M' + f(x0 + (m[0] - mw / 2) * cs + (i + 0.5) * px) + ' ' + f(y0 + (m[1] - 0.5) * cs + (j + 0.5) * px) + 'h0'); });
    mo = '<path ' + paint(a, 'stroke') + ' stroke-width="' + f(cs * 0.42) + '" stroke-linecap="round" d="' + d.join('') + '"/>';
  }
  return '<g opacity="' + (st === 'sleeping' ? 0.72 : 1) + '">' + out + '</g><g class="eyes">' + eo + '</g>' + mo + gridDetail(Lo, P, x0, y0, cs);
}

// cube: the grid extruded backwards into voxels, seen from front-right-above;
// the front face is the grid itself under an affine transform
const SH = 0.12, BX = 0.5, BY = 0.38, DEPTH = 3;
function cube(Lo, st, P) {
  const w = Lo.maxC - Lo.minC + 1;
  const { cs } = fit(Lo, 0, DEPTH * BX, w * SH + DEPTH * BY);
  const bx = DEPTH * BX * cs, by = -DEPTH * BY * cs;
  const x0 = CX - ((Lo.minC + Lo.maxC + 1) * cs + bx) / 2;
  const y0 = CY - ((Lo.minR + Lo.maxR + 1) * cs + (Lo.minC + Lo.maxC + 1) * cs * SH + by) / 2;
  const pt = (c, r) => [x0 + c * cs, y0 + r * cs + c * cs * SH];
  const colour = cellColour(Lo, P), strips = [];
  const shade = (col, light) => (!isHex(col) ? mix(col, '#808080', light ? 0.2 : 0.45) : light && lum(col) > 0.72 ? mix(col, '#000000', 0.07) : mix(col, light ? '#ffffff' : '#000000', light ? 0.22 : 0.3));
  for (const [k, v] of Lo.cells) {
    const [c, r] = k.split(',').map(Number), col = colour(v, c, r) || P.X;
    const quad = (a, b, light) => strips.push([c - r + (light ? 0.5 : 0.4), shade(col, light), [a, b, [b[0] + bx, b[1] + by], [a[0] + bx, a[1] + by]]]);
    if (!Lo.get(c + 1, r)) quad(pt(c + 1, r + 1), pt(c + 1, r), false);
    if (!Lo.get(c, r - 1)) quad(pt(c, r), pt(c + 1, r), true);
  }
  strips.sort((p, q) => p[0] - q[0]);
  const back = strips.map(([, col, q]) => '<polygon ' + paint(col) + ' ' + paint(col, 'stroke') + ' stroke-width=".4" stroke-linejoin="round" points="' + q.map((p) => f(p[0]) + ',' + f(p[1])).join(' ') + '"/>').join('');
  const base = runs(Lo, () => P.X, 0, 0, 1).get(P.X);
  const front = rim(Lo, P, 0, 0, 1).replace(/stroke-width="[^"]*"/, 'stroke-width=".32"') + '<path ' + paint(P.X) + ' d="' + base + '"/>' + pathsOf(runs(Lo, colour, 0, 0, 1)) + face(Lo, st, P, 0, 0, 1) + gridDetail(Lo, P, 0, 0, 1);
  return '<g class="vox">' + back + '<g transform="matrix(' + f(cs) + ' ' + f(cs * SH) + ' 0 ' + f(cs) + ' ' + f(x0) + ' ' + f(y0) + ')">' + front + '</g></g>';
}

// punk: a sticker; the filter dilates the silhouette into a rounded dark
// outline with a hard offset shadow; eyes and mouth are drawn on top
function punkEye(st, x, y, R, ink) {
  const sw = f(R * 0.36), p = st === 'error' ? ERR : ink;
  let out = '<circle cx="' + f(x) + '" cy="' + f(y) + '" r="' + f(R) + '" fill="#ffffff" stroke="' + K + '" stroke-width="' + sw + '"/>';
  const k = R * 0.42, line = (d) => '<path d="' + d + '" stroke="' + p + '" stroke-width="' + f(R * 0.34) + '" fill="none" stroke-linecap="round" stroke-linejoin="round"/>';
  if (st === 'done') return out + line('M' + f(x - R * 0.5) + ' ' + f(y + R * 0.2) + 'q' + f(R * 0.5) + ' ' + f(-R * 0.8) + ' ' + f(R) + ' 0');
  if (st === 'sleeping') return out + line('M' + f(x - R * 0.55) + ' ' + f(y) + 'q' + f(R * 0.55) + ' ' + f(R * 0.5) + ' ' + f(R * 1.1) + ' 0');
  if (st === 'error') return out + line('M' + f(x - k) + ' ' + f(y - k) + 'l' + f(2 * k) + ' ' + f(2 * k) + 'm0 ' + f(-2 * k) + 'l' + f(-2 * k) + ' ' + f(2 * k));
  const pr = R * (st === 'needs' ? 0.62 : 0.5), dx = st === 'thinking' ? R * 0.25 : 0, dy = st === 'thinking' ? -R * 0.25 : st === 'working' ? R * 0.15 : 0;
  out += '<circle cx="' + f(x + dx) + '" cy="' + f(y + dy) + '" r="' + f(pr) + '" fill="' + p + '"/><circle cx="' + f(x + dx + pr * 0.35) + '" cy="' + f(y + dy - pr * 0.4) + '" r="' + f(pr * 0.34) + '" fill="#ffffff"/>';
  if (st === 'working') out += '<path d="M' + f(x - R) + ' ' + f(y - R * 0.1) + 'a' + f(R) + ' ' + f(R) + ' 0 0 1 ' + f(2 * R) + ' 0z" fill="' + K + '"/>';
  return out;
}
function punkMouth(st, x, y, w, c) {
  const a = '" stroke="' + c + '" stroke-width="' + f(w * 0.22) + '" fill="none" stroke-linecap="round" stroke-linejoin="round"/>';
  if (st === 'needs') return '<ellipse cx="' + f(x) + '" cy="' + f(y + 1) + '" rx="' + f(w * 0.24) + '" ry="' + f(w * 0.32) + '" fill="' + c + '"/>';
  if (st === 'done') return '<path d="M' + f(x - w / 2) + ' ' + f(y - 1) + 'q' + f(w / 2) + ' ' + f(w * 0.85) + ' ' + f(w) + ' 0z" fill="' + c + '" stroke="' + c + '" stroke-width="' + f(w * 0.12) + '" stroke-linejoin="round"/>';
  if (st === 'error') return '<path d="M' + f(x - w / 2) + ' ' + f(y + 2) + 'q' + f(w / 4) + ' -3 ' + f(w / 2) + ' 0t' + f(w / 2) + ' 0' + a;
  if (st === 'sleeping') return '<circle cx="' + f(x) + '" cy="' + f(y + 1) + '" r="' + f(w * 0.14) + '" fill="' + c + '"/>';
  if (st === 'thinking') return '<path d="M' + f(x - w * 0.22) + ' ' + f(y + 1.5) + 'h' + f(w * 0.44) + a;
  return '<path d="M' + f(x - w / 2) + ' ' + f(y) + 'q' + f(w / 2) + ' ' + f(w * (st === 'working' ? 0.3 : 0.5)) + ' ' + f(w) + ' 0' + a;
}
function punk(Lo, st, P, uid) {
  const { cs, x0, y0 } = fit(Lo, 1.6);
  const id = 'pk' + uid, R = f(cs * 0.45);
  const defs = '<filter id="' + id + '" x="-20%" y="-20%" width="145%" height="145%" color-interpolation-filters="sRGB">'
    + '<feMorphology in="SourceAlpha" operator="dilate" radius="' + R + '"/><feGaussianBlur stdDeviation="' + f(cs * 0.22) + '"/>'
    + '<feComponentTransfer result="m"><feFuncA type="linear" slope="6" intercept="-2"/></feComponentTransfer>'
    + '<feFlood flood-color="' + K + '"/><feComposite in2="m" operator="in" result="o"/>'
    + '<feOffset in="o" dx="' + f(cs * 0.55) + '" dy="' + f(cs * 0.55) + '" result="s"/>'
    + '<feMerge><feMergeNode in="s"/><feMergeNode in="o"/><feMergeNode in="SourceGraphic"/></feMerge></filter>';
  let out = '<g filter="url(#' + id + ')">' + pathsOf(runs(Lo, (v, c, r) => (v === 'E' ? P[(c < Lo.model.e[1] ? Lo.eyes[0] : Lo.eyes[1]).code] : P[v]), x0, y0, cs)) + '</g><g class="eyes">';
  for (const eye of Lo.eyes) out += punkEye(st, x0 + (eye.x + 1) * cs, y0 + (eye.y + 1) * cs, cs * 1.02, K);
  out += '</g>';
  const m = Lo.model.m;
  if (m) {
    const code = Lo.get(Math.floor(m[0]), Math.floor(m[1])) || 'X';
    out += punkMouth(st, x0 + m[0] * cs, y0 + m[1] * cs, cs * (m[2] || 2) * 0.8, lum(P[code]) >= 0 && lum(P[code]) < 0.4 ? '#ffffff' : K);
  }
  return { defs, body: out + gridDetail(Lo, P, x0, y0, cs) };
}

// ansi: two block characters per cell, with the pixel face over the text
const MONO = 'font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,DejaVu Sans Mono,monospace"';
function ansi(Lo, st, P) {
  const { cs, x0, y0 } = fit(Lo, 0), w = Lo.maxC - Lo.minC + 1;
  const colour = cellColour(Lo, P);
  const text = (r, inner) => '<text class="ln" x="' + f(x0 + Lo.minC * cs) + '" y="' + f(y0 + (r + 0.8) * cs) + '" ' + MONO + ' font-size="' + f(cs * 1.16) + '" textLength="' + f(w * cs) + '" lengthAdjust="spacingAndGlyphs" xml:space="preserve">' + inner + '</text>';
  let out = '';
  for (let r = Lo.minR; r <= Lo.maxR; r++) {
    let line = '', cur, buf = '';
    const flush = () => { if (buf) line += cur ? '<tspan ' + paint(cur) + '>' + buf + '</tspan>' : buf; buf = ''; };
    for (let c = Lo.minC; c <= Lo.maxC; c++) {
      const v = Lo.get(c, r), col = v ? colour(v, c, r) : null;
      if (col !== cur) { flush(); cur = col; }
      buf += col ? '██' : '  ';
    }
    flush();
    out += text(r, line);
  }
  return rim(Lo, P, x0, y0, cs) + out + face(Lo, st, P, x0, y0, cs) + gridDetail(Lo, P, x0, y0, cs);
}

// typeset / unicode: the animal's text lines with eye and mouth slots
const GLYPHS = {
  typeset: {
    e: { idle: 'oo', thinking: 'o-', working: '==', needs: 'OO', done: '^^', error: 'xx', sleeping: '--' },
    m: { idle: 'w', thinking: '.', working: '_', needs: 'o', done: 'v', error: '~', sleeping: '.' },
  },
  unicode: {
    e: { idle: '◉◉', thinking: '◕◕', working: '◒◒', needs: '●●', done: '◠◠', error: '××', sleeping: '‿‿' },
    m: { idle: 'ω', thinking: '·', working: '▿', needs: '○', done: '▽', error: '⌒', sleeping: '·' },
  },
};
const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
function textArt(Lo, st, P, style, acc) {
  const ascii = style === 'typeset', G = GLYPHS[style];
  const frames = acc === 'glasses' || acc === 'shades';
  const lines = (ascii ? Lo.model.t : Lo.model.u).map((line) => frames
    ? line.replaceAll('{e}', acc === 'shades' ? '[{e}]' : '({e})') : line);
  const ink = 'color-mix(in srgb,' + P.A + ' 60%,currentColor)';
  const width = (line) => [...line.replace(/\{[em]\}/g, 'o').replace(/¦/g, '')].length;
  const o = OVERLAYS[acc], below = o?.at === 'n' || acc === 'scarf';
  const above = acc === 'cap' ? 1.7 : o && !below ? 1 : 0;
  const n = lines.length, len = Math.max(...lines.map(width)) + (acc === 'headphones' ? 2 : 0);
  const fs = Math.min(22, BW / (len * .61), BH / ((n + above + Number(below)) * 1.08));
  const cw = fs * .61, lh = fs * 1.08, top = CY - (n - 1 - above + Number(below)) * lh / 2 + fs * .35;
  const text = (x, y, col, inner) => `<text x="${x}" y="${f(y)}" ${paint(col)}>${inner}</text>`;
  let out = '', eyes = '';
  lines.forEach((line, i) => {
    const y = top + i * lh, w = width(line);
    // Fixed slots keep fallback glyph widths from moving the eyes or mouth.
    const xs = Array.from({ length: w }, (_, k) => f(CX + (k - (w - 1) / 2) * cw));
    let body = false, col = 0, row = '', e = 0;
    for (const part of line.split(/(\{e\}|\{m\}|¦)/)) {
      if (!part) continue;
      if (part === '¦') { body = !body; continue; }
      if (part === '{e}') {
        eyes += text(xs[col++], y, st === 'error' ? ERR : ink, G.e[st][e++]);
        row += '\u00a0';
      } else if (part === '{m}') {
        row += `<tspan ${paint(ink)}>${G.m[st]}</tspan>`;
        col++;
      } else {
        row += body ? `<tspan ${paint(P.X)}>${esc(part)}</tspan>` : esc(part).replaceAll(' ', '\u00a0');
        col += [...part].length;
      }
    }
    out += text(xs.join(' '), y, 'currentColor', row);
    if (e && frames) out += at(xs[w - 2], y - fs * .7, .75, glint);
    if (e && acc === 'headphones') out += wear('beat', text(f(CX - (len - 1) * cw / 2), y, ink, '[') + text(f(CX + (len - 1) * cw / 2), y, ink, ']'));
  });
  out += `<g class="eyes">${eyes}</g>`;
  if (o || below) {
    const glyph = o ? o.x[ascii ? 0 : 1] : '===~';
    const x = o?.at === 's' ? CX - (len - 2) * cw / 2 : CX, y = below ? top + n * lh : top - lh;
    const item = text(f(x), y, acc === 'crown' ? '#ffcf4d' : acc === 'flower' ? '#ff9fc0' : ink, esc(glyph));
    if (acc === 'cap') out += item + at(x, y - fs * .87, fs / 22, propeller);
    else if (acc === 'crown') out += item + at(x + cw, y - fs * .7, .75, glint);
    else out += wear(above && acc !== 'flower' ? 'pom' : acc, item);
  }
  const last = width(lines[n - 1]);
  out += '<rect class="cur" x="' + f(CX + last * fs * 0.3 + 1) + '" y="' + f(top + (n - 1) * lh - fs * 0.12) + '" width="' + f(fs * 0.55) + '" height="' + f(fs * 0.14) + '" ' + paint(P.A) + '/>';
  return `<g ${MONO} font-size="${f(fs)}" font-weight="700" text-anchor="middle" xml:space="preserve">${out}</g>`;
}

// Storybook. A common eye line and collar let all thirty silhouettes wear
// the same accessories. Draw one side of paired details, then reflect it.
function story(s, st, P, uid) {
  const animal = s.animal, id = 'coat' + uid;
  const ink = '#302239', cream = '#fff6df', rose = '#ff8191', honey = '#ffb444';
  const base = s.palette === 'ink' ? '#485269' : P.X;
  const light = mix(base, '#fff6e4', .37), dark = mix(base, '#59264e', .29);
  const trim = P.nat ? P.S : mix(base, ink, .43);
  const accent = P.nat ? '#ff786a' : P.A;
  const coat = `url(#${id})`;
  const defs = `<linearGradient id="${id}" x1=".3" x2=".6" y2="1"><stop stop-color="${light}"/><stop offset=".56" stop-color="${base}"/><stop offset="1" stop-color="${dark}"/></linearGradient>`;
  const path = (d, fill = coat, stroke = ink, w = 3.3) => `<path d="${d}" fill="${fill}" stroke="${stroke}" stroke-width="${w}"/>`;
  const line = (d, color = ink, w = 3) => path(d, 'none', color, w);
  const spot = (x, y, rx, ry, fill, w = 0) => `<ellipse cx="${x}" cy="${y}" rx="${rx}" ry="${ry}" fill="${fill}" stroke="${ink}" stroke-width="${w}"/>`;
  const pair = (part) => part + `<g transform="translate(120) scale(-1 1)">${part}</g>`;
  const round = 'M60 24C92 24 106 42 106 70Q111 106 60 106Q9 106 14 70C14 42 28 24 60 24Z';
  const paws = pair(path('M24 85Q16 108 34 110Q47 112 48 102', coat));
  const belly = spot(60, 91, 23, 12, cream);
  const mitts = pair(path('M23 80Q21 94 34 94Q45 92 36 81', coat, ink, 2.7));
  const mask = path('M60 49C30 20 7 82 39 96Q60 106 81 96C113 82 90 20 60 49Z', cream, 'none');
  const whiskers = pair(line('M23 68L6 66M23 74L9 79', ink, 2.7));
  const ears = (r, inner) => pair(spot(25, 33, r, r, coat, 3.3) + spot(25, 33, r - 7, r - 7, inner));
  const point = pair(path('M15 55Q10 29 16 13Q22 8 46 31') + path('M22 42L21 23L36 33Z', rose, 'none'));
  let back = '', shape = path(round), detail = '', feet = paws, front = mitts;
  let muzzle = '', nose = '', y = 59, fur = base;
  switch (animal) {
    case 'cat':
      back = point;
      detail = pair(path('M43 28Q48 42 51 26M16 55L27 58L15 61', trim, 'none')) + path('M55 26Q60 49 65 26', trim, 'none') + whiskers;
      muzzle = 'kit'; break;
    case 'fox':
      back = pair(path('M19 53Q8 33 9 10Q27 11 46 34') + path('M15 34L11 12Q23 15 31 22L22 25Z', trim, 'none') + path('M21 45L18 25L37 37Z', cream, 'none'));
      shape = path('M60 24Q92 24 102 56L112 65L104 68L112 76Q98 81 92 95Q60 116 28 95Q22 81 8 76L16 68L8 65L18 56Q28 24 60 24Z');
      detail = path('M14 75Q38 58 60 69Q82 58 106 75Q96 79 90 94Q60 113 30 94Q24 79 14 75', cream, 'none') + pair(spot(39, 45, 6, 3, cream));
      muzzle = 'kit'; break;
    case 'bear': case 'panda': case 'tiger': case 'lion': case 'raccoon':
      back = ears(17, rose);
      if (animal === 'panda') {
        back = pair(spot(26, 31, 18, 18, trim, 3));
        detail = pair(path('M25 58C35 34 56 46 50 62C42 80 18 77 25 58', trim, 'none'));
        fur = trim;
      } else if (animal === 'tiger') {
        detail = pair(path('M40 30L50 42L49 27M18 48L31 53L16 54M16 65L28 68L16 73', trim, 'none')) + path('M54 26L60 43L66 26', trim, 'none') + whiskers;
      } else if (animal === 'lion') {
        back = path('M60 13Q79 -1 88 21Q112 16 108 40Q128 49 109 66Q126 88 102 93Q101 115 79 104Q60 125 41 104Q19 115 18 93Q-6 88 11 66Q-8 49 12 40Q8 16 32 21Q41 -1 60 13Z', trim) + ears(12, rose);
        shape = spot(60, 64, 42, 40, coat, 3);
      } else if (animal === 'raccoon') {
        back = point;
        detail = path('M16 56Q41 34 60 57Q79 34 104 56Q81 86 60 67Q39 86 16 56', trim, 'none');
        fur = trim;
      }
      detail += spot(60, 74, 16, 12, cream);
      muzzle = 'kit'; break;
    case 'pup':
      detail = pair(path('M34 31C16 16 -3 65 12 74Q23 81 25 53L30 41', trim)) + spot(60, 74, 16, 13, cream);
      muzzle = 'kit'; break;
    case 'bunny': case 'mouse': case 'koala': case 'monkey':
      if (animal === 'bunny') {
        back = pair(path('M29 44C-2 -1 39 -13 47 35') + path('M35 37Q16 3 34 18L42 35', rose, 'none'));
        shape = path('M60 32C92 32 109 58 106 77Q104 106 60 106Q16 106 14 77C11 58 28 32 60 32Z');
      } else if (animal === 'monkey') {
        back = pair(spot(18, 60, 15, 16, coat, 3) + spot(18, 60, 9, 9, rose));
        detail = mask; fur = cream;
      } else {
        back = ears(22, animal === 'koala' ? cream : rose);
        detail = animal === 'mouse' ? whiskers : pair(spot(39, 45, 6, 3, cream));
      }
      muzzle = 'kit'; break;
    case 'sheep':
      back = pair(path('M35 45Q-3 33 6 58Q16 70 35 45', trim));
      shape = path('M60 19Q85 8 91 29Q113 26 105 51Q123 65 105 78Q111 100 85 100Q74 117 60 104Q46 117 35 100Q9 100 15 78Q-3 65 15 51Q7 26 29 29Q35 8 60 19Z');
      detail = spot(60, 62, 36, 31, trim) + path('M30 33Q34 52 49 41Q58 57 72 41Q86 51 90 33', coat, ink, 2.5);
      fur = trim; muzzle = 'kit'; break;
    case 'cow': case 'pig':
      back = pair(path('M41 32Q21 9 7 24Q8 48 30 44', trim));
      if (animal === 'cow') {
        back += pair(path('M43 31Q31 29 29 12Q15 31 33 39', honey));
        detail = path('M30 35Q48 20 74 27Q69 42 55 39Q36 46 30 35', trim, 'none');
      }
      detail += spot(60, 70, animal === 'cow' ? 20 : 15, 11, '#ffabb5', 2.5) + pair(spot(54, 69, 2.7, 4, '#9d465e'));
      muzzle = 'snout'; y = 55; break;
    case 'penguin': case 'chick': case 'owl': case 'duck':
      feet = pair(spot(38, 103, 14, 7, honey, 3));
      front = pair(path('M18 68C-2 91 25 110 31 83', coat));
      if (animal === 'owl') {
        back = point;
        detail = pair(spot(39, 58, 20, 20, cream, 2.5) + line('M44 84l5 4 5-4', trim));
      } else if (animal === 'penguin') detail = mask;
      else back = path('M55 33Q28 3 59 19Q85 6 66 32');
      if (animal === 'penguin' || animal === 'owl') fur = cream;
      muzzle = 'bill'; break;
    case 'frog':
      shape = path('M60 34C41 5 12 19 18 49Q-3 104 60 104Q123 104 102 49C108 19 79 5 60 34Z');
      y = 42; fur = cream;
      detail = pair(spot(39, y, 15, 16, cream)) + belly; break;
    case 'bat':
      back = point + pair(path('M34 65Q20 39 3 43Q12 63 5 85Q19 76 23 97L36 88Z', trim));
      shape = spot(60, 65, 37, 40, coat, 3);
      detail = pair(path('M50 75L54 84L58 75Z', cream, ink, 1.8)); break;
    case 'robot':
      back = line('M60 32V14', ink, 5) + spot(60, 13, 7, 7, accent, 3) + pair(spot(14, 61, 10, 16, accent, 3));
      shape = path('M38 25H82Q107 25 107 50V75Q107 99 82 99H38Q13 99 13 75V50Q13 25 38 25Z');
      detail = path('M45 40H75Q98 40 98 62T75 84H45Q22 84 22 62T45 40Z', ink) + pair(spot(53, 91, 3, 2, trim));
      fur = ink; front = ''; break;
    case 'ghost':
      shape = path('M60 21C106 21 94 76 111 91Q111 111 90 99Q76 118 60 103Q32 120 29 97Q4 108 13 81C21 56 12 21 60 21Z');
      feet = ''; front = pair(path('M24 79Q24 63 36 82', coat, ink, 2.6)); break;
    case 'octopus':
      shape = path('M60 20C103 20 106 55 98 80Q123 90 109 100Q97 107 89 94Q87 118 69 102Q59 121 49 102Q27 118 28 94Q12 112 5 97Q0 87 22 80C14 55 17 20 60 20Z');
      feet = front = ''; detail = pair(spot(33, 42, 4, 3, light)); break;
    case 'axolotl':
      back = pair(path('M29 54C-10 34 14 10 25 45C4 6 34 4 33 42C40 21 52 39 34 56Z', trim));
      shape = spot(60, 68, 47, 36, coat, 3.3); detail = belly; break;
    case 'snake':
      feet = path('M21 87Q101 70 109 92Q122 116 42 109Q-3 112 21 87Z');
      shape = path('M60 24C108 24 122 75 76 84L85 97Q63 105 40 97L44 84C-2 75 12 24 60 24Z');
      front = path('M60 72V85L54 90L60 86L66 90Z', rose, '#c93661', 2.8); break;
    case 'whale':
      back = path('M39 34Q17 15 30 12Q43 11 44 30Q53 1 64 16Q69 23 48 31', '#83dbfa', ink, 2.5) + path('M84 84Q108 76 96 48Q109 48 109 60Q119 52 117 69L95 90Z');
      shape = path('M57 28C111 28 82 81 111 78Q102 107 57 107Q8 107 8 73Q8 28 57 28Z');
      detail = path('M15 85Q49 96 101 89Q65 121 20 95Z', cream, 'none');
      feet = front = ''; break;
    case 'dino': case 'lizard': case 'turtle':
      back = animal === 'turtle' ? spot(60, 78, 55, 28, trim, 3) + pair(line('M7 82L18 73L8 68', cream, 2))
        : path('M88 74Q108 102 115 72Q123 114 69 102', coat);
      if (animal === 'dino') back += path('M33 35L36 14L49 23L60 8L71 23L84 14L87 35Z', honey);
      detail = belly + pair(spot(49, 39, 5, 4, trim) + spot(36, 45, 3, 2, trim));
      if (animal === 'lizard') front = pair(line('M32 80L20 92M13 91L20 92L22 100M20 92L14 98', dark, 5));
      break;
  }
  const faceInk = lum(fur) < .47 ? cream : ink;
  if (muzzle === 'kit') {
    const c = ['mouse', 'bunny', 'cat'].includes(animal) ? rose : ink;
    nose = animal === 'koala' ? spot(60, 63, 8, 10, ink) : path('M55 67Q60 64 65 67Q66 70 60 73Q54 70 55 67', c, ink, 1.7);
  }
  const mouthInk = ['fox', 'bear', 'panda', 'tiger', 'lion', 'raccoon', 'pup'].includes(animal) ? ink : faceInk;
  let mouth = line('M50 71Q60 81 70 71', mouthInk, 3.4);
  if (muzzle === 'kit') mouth = line('M52 75Q55 80 60 74Q65 80 68 75', mouthInk, 2.6);
  if (muzzle === 'snout') mouth = line('M55 83Q60 87 65 83', mouthInk, 2.6);
  if (animal === 'frog') mouth = line('M40 63Q60 78 80 63', ink, 3.6);
  if (st === 'thinking') mouth = line('M58 75Q64 72 67 75', mouthInk);
  if (st === 'working') mouth = line('M54 74H66', mouthInk);
  if (st === 'needs') mouth = spot(60, 76, 4.6, 5.2, mouthInk);
  if (st === 'error') mouth = line('M52 78Q60 70 68 78', mouthInk, 3.5);
  if (st === 'sleeping') mouth = spot(60, 76, 3, 3, mouthInk);
  if (st === 'done') mouth = path('M51 72Q60 74 69 72Q68 83 60 83Q52 83 51 72Z', '#ed647e', ink, 2.6);
  if (muzzle === 'bill') mouth = animal === 'duck' ? spot(60, 71, 17, 7, honey, 2.7) + line('M44 71Q60 74 76 71', '#a75439', 2)
    : path('M50 67Q60 60 70 67L60 77Z', honey, ink, 2.4);
  if (muzzle === 'snout' && st !== 'idle') mouth = '';
  const shades = s.accessory === 'shades';
  const eye = (x) => {
    if (st === 'done') return line(`M${x - 7} ${y + 2}q7 -12 14 0`, shades ? cream : faceInk, 4.4);
    if (st === 'sleeping') return line(`M${x - 7} ${y}q7 7 14 0`, shades ? cream : faceInk, 3.8);
    const r = st === 'needs' ? 9 : 7;
    const cx = st === 'thinking' ? x + 3 : x, cy = st === 'thinking' ? y - 3 : y;
    let out = spot(cx, cy, r, r + 1.7, ink);
    if (faceInk === cream || shades) out = spot(cx, cy, r + 2, r + 3.5, cream) + out;
    out += spot(cx - 2, cy - 3, 2.6, 2.6, '#fff') + spot(cx + 3, cy + 3.5, 1.4, 1.4, accent);
    if (st === 'working' || st === 'error') {
      const rise = (x < 60 ? 5 : -5) * (st === 'error' ? -1 : 1);
      out += line(`M${x - 7} ${y - 11 - rise / 2}l14 ${rise}`, faceInk, 3.5);
    }
    return out;
  };
  const blush = pair(spot(29, y + 11, 7, 4, rose));
  const lenses = shades ? pair(spot(39, y, 15, 14, ink)) : '';
  const eyes = lenses + `<g class="eyes">${eye(39)}${eye(81)}</g>`;
  const shine = line('M42 34Q48 30 55 30', '#fff', 3.6);
  let extra = '';
  switch (s.accessory) {
    case 'shades': case 'glasses': {
      extra = pair(spot(39, y, 15, 14, 'none', 3.4) + line(`M29 ${y - 3}l6 -6`, '#fff', 2.3)) + line(`M54 ${y}q6 -5 12 0`) + at(92, y - 8, .8, glint);
      break;
    }
    case 'bow': extra = wear('bow', path('M60 94Q32 73 42 106L60 99L78 106Q88 73 60 94Z', accent) + spot(60, 96, 6, 6, accent, 2.6)); break;
    case 'scarf': extra = wear('scarf', path('M78 92L92 112L103 104L91 86Z', accent)) + path('M22 83Q60 95 98 83Q110 91 95 98Q60 109 25 98Q10 91 22 83Z', accent) + line('M69 91L73 102M76 90L80 101', cream, 3); break;
    case 'flower': extra = wear('flower', at(0, 0, animal === 'frog' ? .65 : .88, path('M29 31C15 9 47 10 37 29C55 15 62 42 40 37C56 52 28 61 31 41C17 57 7 34 29 31Z', accent, ink, 2.6) + spot(33, 34, 6, 6, honey, 2))); break;
    case 'headphones': extra = line('M11 62C6 -2 114 -2 109 62', ink, 7) + pair(spot(14, 62, 10, 16, accent, 3) + wear('beat', line('M10 59v6M14 55v14M18 58v8', ink, 2.2))); break;
    case 'party': extra = path('M44 30L58 8L76 30Z', accent) + line('M51 23L66 20', cream, 4) + wear('pom', spot(58, 8, 5, 5, honey, 2)); break;
    case 'beanie': extra = path('M31 36Q32 10 60 10T89 36Z', accent) + wear('pom', spot(60, 10, 7, 7, cream, 2.5)) + path('M30 28Q60 19 90 28L90 37Q60 30 30 37Z', accent); break;
    case 'cap': extra = path('M32 33Q35 16 60 16T88 33Z', accent) + path('M36 33Q69 15 100 32Q68 43 36 33Z', accent) + at(60, 8, 1.18, propeller); break;
    case 'crown': extra = path('M42 31L37 10L51 19L60 5L69 19L83 10L78 31Z', '#ffcf4d') + spot(60, 23, 4, 4, rose, 1.7) + at(75, 20, 1, glint); break;
  }
  if (animal === 'frog' && OVERLAYS[s.accessory]?.at === 't') extra = at(10, 0, .83, extra);
  const body = `<g stroke-linejoin="round" stroke-linecap="round"><g class="tuft">${back}</g>${feet}${shape}${detail}<g opacity=".52">${shine}</g>${front}${blush}${nose}${mouth}${eyes}${extra}</g>`;
  return { defs, body };
}

// state extras: amber badge, sparkles, z, thinking dots
function fx(st, a) {
  if (st === 'needs') return '<g class="bell"><circle cx="110" cy="10" r="8.5" fill="' + NEED + '"/><path d="M110 4.8v6" stroke="#3a2306" stroke-width="2.6" stroke-linecap="round"/><circle cx="110" cy="14.6" r="1.5" fill="#3a2306"/></g>';
  if (st === 'done') return '<path class="spk" d="M111 1l2.2 6 6 2.2-6 2.2-2.2 6-2.2-6-6-2.2 6-2.2z" fill="' + OK + '"/><path class="spk k2" d="M113 24l1.4 3.8 3.8 1.4-3.8 1.4-1.4 3.8-1.4-3.8-3.8-1.4 3.8-1.4z" fill="' + OK + '"/>';
  if (st === 'sleeping') return '<text class="zz" x="104" y="17" fill="#8a8fa0" font-size="13" font-weight="700" font-family="system-ui,sans-serif">z</text><text class="zz z2" x="112" y="8" fill="#8a8fa0" font-size="9" font-weight="700" font-family="system-ui,sans-serif">z</text>';
  if (st === 'thinking') return '<g class="think" ' + paint(a) + '><circle cx="107" cy="19" r="2"/><circle cx="112" cy="12" r="2.6"/><circle cx="116" cy="4.5" r="3.2"/></g>';
  return '';
}

let counter = 0;
export function render(spec, state, opts = {}) {
  const s = normalize(spec), st = STATES.includes(state) ? state : 'idle';
  const uid = String(opts.uid ?? 'a' + (++counter)).replace(/[^A-Za-z0-9_-]/g, '') || 'a';
  const model = ANIMALS[s.animal], P = colours(s, model, s.style === 'punk' || s.style === 'bitpunk');
  let defs = '', body;
  if (s.style === 'story') ({ defs, body } = story(s, st, P, uid));
  else if (s.style === 'typeset' || s.style === 'unicode') body = textArt({ model }, st, P, s.style, s.accessory);
  else {
    const Lo = layout(model, s.accessory);
    if (s.style === 'dot') body = dot(Lo, st, P);
    else if (s.style === 'cube') body = cube(Lo, st, P);
    else if (s.style === 'punk') ({ defs, body } = punk(Lo, st, P, uid));
    else if (s.style === 'ansi') body = ansi(Lo, st, P);
    else body = bit(Lo, st, P, s.style === 'bitpunk');
  }
  return '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 120" class="av av-' + s.style + ' st-' + st + ' mo-' + s.motion + '" aria-hidden="true">'
    + (defs ? '<defs>' + defs + '</defs>' : '') + '<g class="pose">' + body + '</g>' + fx(st, P.A) + '</svg>';
}
