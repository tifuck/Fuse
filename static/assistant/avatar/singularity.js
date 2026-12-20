import { path, stroke, dot, group, eye } from './drawing.js';

const cold = 'var(--cold)', arc = 'var(--arc)', white = '#f5fcff';
const boundary = 'M60 24C79 23 96 40 96 59C96 80 80 96 60 96C40 96 24 80 24 60C24 40 41 24 60 24Z';
const orbit = 'M60 20A40 40 0 1 1 60 100A40 40 0 1 1 60 20';
const streaks = 'M11 65Q20 32 42 26M24 31Q42 11 74 17M87 24Q103 33 105 54M108 64Q104 80 94 88M77 104Q46 113 26 89M14 79L16 83';
const wind = 'M1 86C28 76 9 55 30 34C55 9 92 26 115 35C84 31 52 12 33 39C17 59 32 76 1 86ZM119 34C93 44 111 64 90 86C65 111 31 95 6 85C36 90 69 108 87 81C103 59 87 44 119 34Z';
const specks = [[8,64,1],[13,40,.7],[29,20,1],[46,11,.7],[56,15,.8],[82,13,.8],[93,29,.5],
  [108,50,1],[110,73,.8],[100,84,.6],[88,101,1],[68,110,.8],[36,102,.9],[27,94,.6],[19,86,.9]];
const stars = group('v-dust', specks.map(([x,y,r]) => dot(x,y,r,white)).join(''));
const glints = path('M15 45L18 39L19 32L20 38L26 40L20 41L18 48L18 42ZM83 100L88 97L90 91L90 97L95 98L90 99L88 104L88 99Z', white);

// The far side of the tilted stream bends over the top, then doubles back
// under the silhouette. The gradients belong to this portrait, not the page.
function layers(id) {
  const ref = key => `url(#${id}-${key})`;
  const stops = entries => entries.map(([offset,color,opacity=1]) =>
    `<stop offset="${offset}" stop-color="${color}" stop-opacity="${opacity}"/>`).join('');
  const defs = `<defs><radialGradient id="${id}-a">${stops([
    [.52,arc],[.607,white],[.637,cold,.91],[.685,arc,.78],[.795,arc,.29],[1,arc,0],
  ])}</radialGradient><linearGradient id="${id}-b" x2="1" y2=".65">${stops([
    [0,cold,0],[.16,white],[.34,cold],[.58,arc,.28],[.85,white],[1,cold,0],
  ])}</linearGradient><radialGradient id="${id}-c" cx=".46" cy=".5" r=".56">${stops([
    [.48,'#000'],[.76,'#010105'],[.92,'#080719'],[1,arc,.58],
  ])}</radialGradient><linearGradient id="${id}-d" x1=".35" y1="0" x2=".65" y2="1">${stops([
    [0,arc,0],[.42,arc,.2],[.60,cold,.74],[.74,arc,.5],[1,arc,0],
  ])}</linearGradient></defs>`;
  const halo = dot(60,60,58,ref('a')) + group('v-wind', path(wind,ref('b')) +
    stroke('M3 83C22 75 9 56 27 36C47 15 67 14 104 31M117 37C99 47 110 62 94 82C74 106 50 106 15 87',.85,ref('b')) +
    stroke('M5 88C30 82 19 60 36 38M118 31C89 39 101 68 81 84',1.25,ref('b'))) +
    group('v-lensing', stroke(streaks,.75,ref('b')) + stroke(orbit,1.6,ref('b'))) +
    group('v-tide', stroke('M18 61C15 23 65 2 96 34M101 57Q99 88 72 98M21 78Q33 106 67 108',.8,cold)) +
    stars + group('v-glints', glints);
  const pool = path(boundary,ref('c')) + group('v-depth',
    path('M29 61C41 78 64 41 91 53C70 51 45 97 29 61Z',ref('d')) +
    path('M31 59C48 30 66 62 86 42C66 65 45 35 31 59ZM36 76C61 90 65 58 90 62C69 60 60 95 36 76Z',arc)) +
    group('v-inner', stroke('M29 58Q33 29 60 29M91 66Q86 90 61 91',.8,ref('b')));
  return { behind:defs + halo, detail:group('v-pool',pool) };
}

// The two opposing arcs of lensed light open and close like the cast's lids.
const corona = eye(path('M23 59C21 25 61 9 85 33C57 14 29 31 23 59Z',white),
  stroke('M24 56Q30 25 59 23',1.1,cold), stroke('M28 43Q38 26 56 24',.7,arc)) +
  eye(path('M97 59C100 94 59 111 34 86C62 107 91 89 97 59Z',white),
    stroke('M96 64Q90 95 61 97',1.1,cold), stroke('M92 77Q82 94 64 96',.7,arc));

export const VOID = {
  name:'Void', color:'#4731df', accent:'#99e3ff', trick:'collapse', action:'Bend time', blink:'eclipse', period:6.8,
  body:boundary, layers, eyes:corona, features:'',
  prop:group('v-fall', stroke('M7 65C5 30 46 6 78 18C101 26 107 46 99 70',1.35,cold) + dot(7,65,4.8,'#afc5ff55') + dot(7,65,2.3,white)) +
    group('v-echo', stroke(orbit,1,white)),
  response:group('affection',stroke(orbit,1.6,cold)) + group('cheer',stroke(streaks,1.2,white)),
  signals:{ working:group('v-flow',stroke(orbit,2,white)) },
};
