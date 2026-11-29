// Avatar renderer: render(spec, state, {uid}) -> SVG string. No dependencies,
// no DOM. Styles share one grid model per animal (models.js).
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
  const o = OVERLAYS[acc];
  if (o) {
    const [ac, ar] = o.at === 't' ? top : o.at === 'n' ? neck : side;
    const h = o.g.length, w = o.g[0].length;
    o.g.forEach((row, i) => { for (let j = 0; j < w; j++) if (row[j] !== '.') put(ac - (w >> 1) + j, ar + o.dy - (h - 1) + i, row[j]); });
  } else if (acc === 'glasses') {
    for (const ex of [L, R]) for (let i = -1; i < 3; i++) for (let j = -1; j < 3; j++) {
      const edge = i === -1 || i === 2 || j === -1 || j === 2, corner = (i === -1 || i === 2) && (j === -1 || j === 2);
      if (edge && !corner) put(ex + i, er + j, '7');
    }
    for (let c = L + 3; c < R - 1; c++) put(c, er, '7');
  } else if (acc === 'shades') {
    for (const ex of [L, R]) for (let i = -1; i < 3; i++) for (let j = 0; j < 2; j++) cells.set(key(ex + i, er + j), j === 0 && i === 0 ? '3' : '7');
    for (let c = L + 3; c < R - 1; c++) put(c, er, '7');
  } else if (acc === 'headphones') {
    const row = filled(er), l = row[0], rr = row[row.length - 1], tr = top[1] - 1;
    for (let r = er; r < er + 3; r++) { put(l - 1, r, '1'); put(l, r, '1'); put(rr, r, '1'); put(rr + 1, r, '1'); }
    for (let r = tr + 1; r < er; r++) { put(l - 1, r, '7'); put(rr + 1, r, '7'); }
    for (let c = l; c <= rr; c++) put(c, tr, '7');
  } else if (acc === 'scarf') {
    const [nc, nr] = neck;
    for (const c of filled(nr)) put(c, nr, c % 3 ? '1' : '2');
    for (let r = nr + 1; r < nr + 3; r++) { put(nc - 3, r, r % 2 ? '1' : '2'); put(nc - 2, r, '1'); }
  }
  let minC = 1e9, maxC = -1e9, minR = 1e9, maxR = -1e9;
  for (const k of cells.keys()) {
    const [c, r] = k.split(',').map(Number);
    minC = Math.min(minC, c); maxC = Math.max(maxC, c); minR = Math.min(minR, r); maxR = Math.max(maxR, r);
  }
  const eyes = [L, R].map((ex) => {
    if (get(ex, er) !== 'E') return null;
    const count = {};
    for (let i = -1; i < 3; i++) for (let j = -1; j < 3; j++) {
      const v = get(ex + i, er + j);
      if (v && v !== 'E' && !(i >= 0 && i < 2 && j >= 0 && j < 2)) count[v] = (count[v] || 0) + 1;
    }
    const code = Object.keys(count).sort((p, q) => count[q] - count[p])[0] || 'X';
    return { x: ex, y: er, code };
  });
  return { cells, get, minC, maxC, minR, maxR, eyes, model };
}

// state art: 4x4 eye bitmaps and 2-row mouth bitmaps, half a cell per pixel
const EYE = {
  idle: ['.kk.', 'kkwk', 'kkkk', '.kk.'], thinking: ['.kkw', '.kkk', '..k.', '....'],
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
  return { bg: L < 0 ? null : surround, ink, hl: ink === '#ffffff' ? ink : '#ffffff' };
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
    if (!eye) continue;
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
    return eye ? inks(P[eye.code], P.A).bg : null;
  };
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
  return '<g class="spr" shape-rendering="crispEdges">' + out + face(Lo, st, P, x0, y0, cs) + '</g>';
}

// dot: a round dot per cell (zero-length round-capped strokes), halftone on
// the bottom edge, eyes and mouth as accent dots; four shimmer groups
function dot(Lo, st, P) {
  const { cs, x0, y0 } = fit(Lo, 0);
  const a = st === 'needs' ? NEED : st === 'error' ? ERR : st === 'done' ? OK : P.A;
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
    if (!eye) continue;
    const ex = eye.x, y = eye.y, cx = ex + 0.5, pts = [];
    if (st === 'done') pts.push([ex, y + 0.5, 2.6], [cx, y - 0.3, 2.6], [ex + 1, y + 0.5, 2.6]);
    else if (st === 'sleeping') pts.push([ex, y + 0.8, 2], [cx, y + 0.95, 2], [ex + 1, y + 0.8, 2]);
    else if (st === 'error') pts.push([ex, y, 2.2], [ex + 1, y + 1, 2.2], [ex + 1, y, 2.2], [ex, y + 1, 2.2]);
    else if (st === 'thinking') pts.push([ex + 0.8, y + 0.1, 3.6]);
    else if (st === 'working') pts.push([cx, y + 0.6, 3.4], [ex, y - 0.1, 1.6], [ex + 1, y - 0.1, 1.6]);
    else pts.push([cx, y + 0.5, st === 'needs' ? 5 : 4]);
    for (const [x, yy, r] of pts) eo += '<circle cx="' + f(X(x)) + '" cy="' + f(Y(yy)) + '" r="' + f(r * s) + '" ' + paint(a) + '/>';
  }
  let mo = '';
  if (m) {
    const rows = stretch(MOUTH[st], mw * 2), px = cs / 2, d = [];
    rows.forEach((row, j) => { for (let i = 0; i < row.length; i++) if (row[i] === 'k') d.push('M' + f(x0 + (m[0] - mw / 2) * cs + (i + 0.5) * px) + ' ' + f(y0 + (m[1] - 0.5) * cs + (j + 0.5) * px) + 'h0'); });
    mo = '<path ' + paint(a, 'stroke') + ' stroke-width="' + f(cs * 0.42) + '" stroke-linecap="round" d="' + d.join('') + '"/>';
  }
  return '<g opacity="' + (st === 'sleeping' ? 0.72 : 1) + '">' + out + '</g><g class="eyes">' + eo + '</g>' + mo;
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
  const front = rim(Lo, P, 0, 0, 1).replace(/stroke-width="[^"]*"/, 'stroke-width=".32"') + '<path ' + paint(P.X) + ' d="' + base + '"/>' + pathsOf(runs(Lo, colour, 0, 0, 1)) + face(Lo, st, P, 0, 0, 1);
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
  for (const eye of Lo.eyes) if (eye) out += punkEye(st, x0 + (eye.x + 1) * cs, y0 + (eye.y + 1) * cs, cs * 1.02, K);
  out += '</g>';
  const m = Lo.model.m;
  if (m) {
    const code = Lo.get(Math.floor(m[0]), Math.floor(m[1])) || 'X';
    out += punkMouth(st, x0 + m[0] * cs, y0 + m[1] * cs, cs * (m[2] || 2) * 0.8, lum(P[code]) >= 0 && lum(P[code]) < 0.4 ? '#ffffff' : K);
  }
  return { defs, body: out };
}

// ansi: two block characters per cell, typed as text; eyes and mouth are a
// second layer of half blocks
const MONO = 'font-family="ui-monospace,SFMono-Regular,Menlo,Consolas,DejaVu Sans Mono,monospace"';
function ansi(Lo, st, P) {
  const { cs, x0, y0 } = fit(Lo, 0), w = Lo.maxC - Lo.minC + 1;
  const colour = cellColour(Lo, P);
  const text = (r, inner, cls) => '<text class="' + cls + '" x="' + f(x0 + Lo.minC * cs) + '" y="' + f(y0 + (r + 0.8) * cs) + '" ' + MONO + ' font-size="' + f(cs * 1.16) + '" textLength="' + f(w * cs) + '" lengthAdjust="spacingAndGlyphs" xml:space="preserve">' + inner + '</text>';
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
    out += text(r, line, 'ln');
  }
  out = rim(Lo, P, x0, y0, cs) + out;
  // half-block overlay: subpixel (sx, sy) -> colour
  const sub = new Map(), set = (sx, sy, col) => sub.set(sx + ',' + sy, col);
  const stamp = (rows, sx0, sy0, inks) => rows.forEach((row, j) => { for (let i = 0; i < row.length; i++) if (inks[row[i]]) set(sx0 + i, sy0 + j, inks[row[i]]); });
  for (const eye of Lo.eyes) {
    if (!eye) continue;
    const ink = inks(P[eye.code], P.A, st);
    stamp(EYE[st], eye.x * 2, eye.y * 2, { k: ink.ink, w: ink.hl });
  }
  const m = Lo.model.m;
  if (m) {
    const mw = m[2] || 2, code = Lo.get(Math.floor(m[0]), Math.floor(m[1])) || 'X', ink = inks(P[code] || P.X, P.A, st);
    stamp(stretch(MOUTH[st], mw * 2), Math.round((m[0] - mw / 2) * 2), Math.round((m[1] - 0.5) * 2), { k: st === 'error' ? ERR : ink.ink });
  }
  const cols = new Set(sub.values());
  let over = '';
  for (const col of cols) {
    for (let r = Lo.minR; r <= Lo.maxR; r++) {
      let line = '', any = false;
      for (let sx = Lo.minC * 2; sx < (Lo.maxC + 1) * 2; sx++) {
        const t = sub.get(sx + ',' + r * 2) === col, b = sub.get(sx + ',' + (r * 2 + 1)) === col;
        line += t && b ? '█' : t ? '▀' : b ? '▄' : ' ';
        any = any || t || b;
      }
      if (any) over += text(r, '<tspan ' + paint(col) + '>' + line + '</tspan>', 'ov');
    }
  }
  return out + '<g class="eyes">' + over + '</g>';
}

// typeset / unicode: the animal's text lines with eye and mouth slots
const GLYPHS = {
  typeset: {
    e: { idle: 'oo', thinking: 'o-', working: '==', needs: 'OO', done: '^^', error: 'xx', sleeping: '--' },
    e2: { idle: '--', thinking: '-o', working: '--', needs: 'oo', done: '^^', error: 'XX', sleeping: '__' },
    m: { idle: 'w', thinking: '.', working: '_', needs: 'o', done: 'v', error: '~', sleeping: '.' },
    m2: { idle: 'w', thinking: '_', working: '-', needs: 'O', done: 'w', error: '~', sleeping: 'o' },
  },
  unicode: {
    e: { idle: '◉◉', thinking: '◕◕', working: '◒◒', needs: '●●', done: '◠◠', error: '××', sleeping: '‿‿' },
    e2: { idle: '‿‿', thinking: '◔◔', working: '◓◓', needs: '○○', done: '◠◠', error: '✕✕', sleeping: '‿‿' },
    m: { idle: 'ω', thinking: '·', working: '▿', needs: '○', done: '▽', error: '⌒', sleeping: '·' },
    m2: { idle: 'ω', thinking: '‥', working: '▵', needs: '◯', done: 'ω', error: '⌒', sleeping: '∘' },
  },
};
const esc = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
function textArt(Lo, st, P, style, acc) {
  const lines = style === 'typeset' ? Lo.model.t : Lo.model.u, G = GLYPHS[style];
  const ink = isHex(P.A) ? 'color-mix(in srgb,' + P.A + ' 70%,currentColor)' : P.A, eyeCol = st === 'error' ? ERR : ink;
  const seg = (line, eyes, mouth) => {
    let out = '', body = false, e = 0;
    const parts = line.split(/(\{e\}|\{m\}|¦)/);
    for (const part of parts) {
      if (!part) continue;
      if (part === '¦') { body = !body; continue; }
      if (part === '{e}') out += '<tspan ' + paint(eyeCol) + '>' + esc([...eyes][e++ % 2]) + '</tspan>';
      else if (part === '{m}') out += '<tspan ' + paint(ink) + '>' + esc(mouth) + '</tspan>';
      else out += body ? '<tspan ' + paint(P.X) + '>' + esc(part) + '</tspan>' : esc(part);
    }
    return out;
  };
  const plain = (l) => l.replace(/\{[em]\}/g, 'o').replace(/¦/g, '');
  const n = lines.length, len = Math.max(...lines.map((l) => [...plain(l)].length));
  const fs = Math.min(21, BW / (len * 0.6), BH / (n * 1.12)), lh = fs * 1.12, top = CY - (n - 1) * lh / 2 + fs * 0.35;
  const attrs = MONO + ' font-size="' + f(fs) + '" font-weight="700" text-anchor="middle" xml:space="preserve"';
  let out = '';
  lines.forEach((line, i) => {
    const y = f(top + i * lh);
    if (/\{[em]\}/.test(line)) {
      out += '<text class="f1" x="' + CX + '" y="' + y + '" ' + attrs + ' fill="currentColor">' + seg(line, G.e[st], G.m[st]) + '</text>';
      out += '<text class="f2" x="' + CX + '" y="' + y + '" ' + attrs + ' fill="currentColor">' + seg(line, G.e2[st], G.m2[st]) + '</text>';
    } else out += '<text x="' + CX + '" y="' + y + '" ' + attrs + ' fill="currentColor">' + seg(line, '', '') + '</text>';
  });
  const o = OVERLAYS[acc];
  if (o) {
    const glyph = o.x[style === 'typeset' ? 0 : 1], col = acc === 'crown' ? '#ffcf4d' : acc === 'flower' ? '#ff9fc0' : P.A;
    const x = o.at === 's' ? CX - len * fs * 0.3 : CX, y = o.at === 'n' ? top + n * lh - fs * 0.1 : top - lh * 0.95;
    out += '<text x="' + f(x) + '" y="' + f(y) + '" ' + attrs + ' fill="' + col + '">' + esc(glyph) + '</text>';
  }
  const last = [...plain(lines[n - 1])].length;
  out += '<rect class="cur" x="' + f(CX + last * fs * 0.3 + 1) + '" y="' + f(top + (n - 1) * lh - fs * 0.12) + '" width="' + f(fs * 0.55) + '" height="' + f(fs * 0.14) + '" ' + paint(P.A) + '/>';
  return out;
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
  if (s.style === 'typeset' || s.style === 'unicode') body = textArt({ model }, st, P, s.style, s.accessory);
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
