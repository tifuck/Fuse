import { path, stroke, dot, group, at } from './drawing.js';

const body = 'var(--body)', limb = 'var(--limb)', trim = 'var(--trim)', ink = 'var(--ink)';
const coal = '#201c30', shade = '#160f2f59', light = '#fffafe40', ivory = '#fff9e8';
const flame = path('M-28 -9Q-17 -8 -12 -4L-17 -13C-5 -9 11 -16 12 -2C14 14 -4 15 -16 7L-9 6Q-21 2 -28 -9Z', '#ff5026') +
  path('M-17 -4Q-9 1 -4 -4C7 -11 14 4 4 7Q-8 10 -17 -4Z', '#ffbd31') + dot(3, 1, 4, ivory);
const gauntlet = path('M-10 3Q-14 -4 -10 -9Q-8 -12 -1 -11H6Q11 -11 11 -5V4L8 12H-6Z', coal) +
  stroke('M-6 -6V-1M0 -6V-1M6 -6V-1', 5, limb) + stroke('M-9 2L-3 -1', 6, body) + stroke('M-5 10H8', 5, trim);

// The hot inside edges travel with the outer rocks, even when they come apart.
const slab = (name, outline, bevel, shadow, seam) => group('l-slab ' + name,
  path(outline, body) + path(bevel, limb) + path(shadow, shade) + group('l-lava', path(seam, trim)));

export const LEGENDS = {
  skull: {
    name: 'Rattle', color: '#fff0d5', accent: '#44e5ce', trick: 'jawdrop', action: 'Drop jaw', blink: 'wink', period: 4.4,
    body: 'M15 53C15 27 35 15 60 15C87 15 105 30 105 53Q105 61 99 66Q102 75 86 76L83 79L79 75L76 81L69 83L61 84L53 84L43 82L38 78Q19 78 21 67Q15 62 15 53Z',
    behind: group('l-jaw',
      path('M30 72Q33 68 39 75Q60 88 82 73Q90 66 90 76L84 91Q80 99 60 99Q39 99 35 90Z', coal) +
      path('M34 77Q59 96 86 76L81 89Q76 96 60 96Q43 96 38 88Z', limb) +
      path('M35 78Q59 96 85 77Q79 91 60 92Q42 92 35 78Z', body) + stroke('M49 85V89M60 87V91M71 85V89', 2.5, coal)),
    detail: path('M21 67Q34 77 39 69Q53 78 81 69Q102 68 101 36Q111 56 99 66Q102 75 86 76L83 79L79 75L76 81L69 83L61 84L53 84L43 82L38 78Q19 78 21 67Z', '#68386721') +
      stroke('M30 34Q37 25 51 24', 5, '#ffffffaa') + path('M73 17L68 26L74 29L64 37L69 30L63 27L69 16Z', limb) +
      path('M58 54C58 31 26 33 26 55C26 76 58 73 58 54ZM62 54C62 39 79 42 89 38C102 64 85 73 72 68Q62 65 62 54Z', coal) +
      path('M55 70L58 65Q60 61 62 65L65 70Q67 75 60 72Q53 75 55 70Z', coal) +
      group('l-grin', stroke('M49 79V83M60 80V84M71 78V82', 2.6, coal)),
    features: '',
    prop: group('l-clack', stroke('M28 84L18 86M31 90L25 98M92 84L102 86M89 90L95 98', 4, trim)),
  },
  drake: {
    name: 'Cinder', color: '#3b374d', accent: '#ff852d', trick: 'sneeze', action: 'Sneeze fire', blink: 'double', period: 5,
    body: 'M20 55Q19 24 51 24L58 15Q61 12 64 17L69 24Q101 25 100 55C112 75 97 88 60 88C23 88 8 75 20 55Z',
    behind: group('l-horns',
      path('M33 46Q12 35 13 8Q14 5 17 9Q26 22 49 27ZM87 46Q108 35 107 8Q106 5 103 9Q94 22 71 27Z', trim) +
      path('M13 8Q14 5 17 9Q23 18 34 21L29 29Q18 22 13 8ZM107 8Q106 5 103 9Q97 18 86 21L91 29Q102 22 107 8Z', '#ffda81')) +
      path('M30 48L5 33Q1 50 12 57L8 61L25 69ZM90 48L115 33Q119 50 108 57L112 61L95 69Z', limb) +
      path('M25 51L10 41Q12 53 24 56ZM95 51L110 41Q108 53 96 56Z', trim) +
      path('M36 73Q13 106 60 106Q107 106 84 73Z', body) + path('M47 79Q23 105 60 105Q97 105 73 79Z', trim) +
      stroke('M43 93Q60 99 77 93', 2.5, '#a42c2755'),
    detail: path('M19 57Q16 79 57 81Q103 83 98 43C112 75 97 88 60 88Q10 88 19 57Z', shade) +
      path('M24 51Q25 27 51 27Q30 35 24 51ZM52 31L60 20L68 31L60 38Z', light) +
      group('l-embers', path('M19 61L31 65L21 69ZM101 61L89 65L99 69ZM55 31L60 24L65 31L60 35Z', trim)) +
      stroke('M35 38L47 40M73 40L85 38', 4, limb),
    features: path('M36 72Q36 62 49 62Q60 66 71 62Q84 62 84 72Q82 81 60 81Q38 81 36 72Z', light) +
      stroke('M52 67L53 68M68 67L67 68', 4, coal) +
      group('l-fangs', path('M43 74L50 76L47 83Q46 85 45 82ZM77 74L70 76L73 83Q74 85 75 82Z', ivory) +
        stroke('M41 73Q60 81 79 73', 3, coal)) + group('l-gasp', dot(60, 77, 5, coal)) +
      group('l-smoke', stroke('M52 67C46 74 29 75 21 68C13 61 26 56 25 64C24 71 6 62 13 51M68 67C74 74 91 75 99 68C107 61 94 56 95 64C96 71 114 62 107 51', 4, '#c6c3d3')) +
      at(60, 76, group('l-burst', flame)),
    prop: group('l-fireball', flame),
  },
  knight: {
    name: 'Rook', color: '#424963', accent: '#ffbf3a', trick: 'visor', action: 'Peek', blink: 'digital', period: 5.6,
    body: 'M18 53C18 28 34 15 60 15C86 15 102 28 102 53V80Q102 88 93 91L67 102Q60 105 53 102L27 91Q18 88 18 80Z',
    behind: stroke('M22 53V66M98 53V66', 20, coal),
    detail: path('M60 58L102 52V80Q102 88 93 91L67 102L60 103Z', shade) +
      path('M18 55L31 57L28 85L56 102L25 90Q18 87 18 80Z', light) +
      path('M20 36Q60 20 100 36L99 59L60 71L21 59Z', '#121322') +
      path('M28 61L60 68L92 61L60 76Z', limb) +
      stroke('M25 86L60 100L95 86', 5, trim) + stroke('M60 73V93', 4, trim) +
      stroke('M37 72V79M47 75V84M73 75V84M83 72V79', 5, coal),
    features: group('l-visor',
      path('M17 48Q14 13 60 13Q106 13 103 48L60 56Z', coal) +
      path('M18 44Q18 12 60 12Q102 12 102 44L60 52Z', body) +
      path('M60 12Q102 12 102 44L60 52Z', shade) +
      path('M23 40Q27 19 53 18L38 39Z', limb) +
      path('M56 12Q60 10 64 12L66 36L60 48L54 36Z', trim) +
      path('M57 13L60 12V36H55Z', '#fff4c975') +
      stroke('M18 41L60 50L102 41', 5, trim) + stroke('M28 43L42 46', 2.5, '#fff3b7')) +
      dot(18, 51, 9, coal) + dot(102, 51, 9, coal) + dot(18, 51, 5.5, trim) + dot(102, 51, 5.5, trim) +
      group('l-salute', gauntlet),
    prop: group('l-lift', gauntlet),
  },
  golem: {
    name: 'Forge', color: '#55475d', accent: '#ff7029', trick: 'scatter', action: 'Break apart', blink: 'soft', period: 5.3,
    body: 'M22 46L44 27L77 25L99 42L92 76L69 84L39 80L23 70Z',
    behind: slab('l-chin', 'M22 71L92 66L98 84L79 101L47 104L26 92Z', 'M22 71L92 66L63 88L30 86Z',
      'M26 92L48 98L75 95L98 84L79 101L47 104Z', 'M27 78L68 84L89 71L71 90L59 88L50 97L54 87L32 84Z'),
    detail: slab('l-west', 'M12 42L30 32L35 47L28 64L39 79L25 86L8 69Z', 'M12 42L30 32L24 47L8 69Z',
      'M8 69L23 62L36 77L25 86Z', 'M30 32L35 47L28 64L39 79L32 76L23 63L27 55L18 53L28 51Z') +
      slab('l-east', 'M85 43L102 32L111 51L110 73L95 86L82 78L93 60Z', 'M85 43L102 32L111 51L93 46Z',
        'M82 78L101 70L111 51L110 73L95 86Z', 'M85 43L93 45L97 58L103 62L96 62L87 81L82 78L93 60Z') +
      slab('l-brow', 'M18 34L35 16L62 13L71 27L57 45L38 40Z', 'M18 34L35 16L62 13L44 23Z',
        'M44 23L62 13L71 27L57 45Z', 'M18 34L56 39L65 24L71 27L57 45L38 40Z') +
      slab('l-crown', 'M61 13L89 18L104 36L64 43L71 27Z', 'M61 13L89 18L104 36L82 23Z',
        'M82 23L104 36L64 43Z', 'M61 13L75 26L70 37L104 36L64 43L71 27Z') +
      path('M34 50L39 43L60 48L81 43L87 49L81 68L60 65L38 68Z', coal) +
      group('l-lava', path('M34 50L39 43L57 47L41 46ZM63 47L81 43L87 49L80 46Z', '#ff8d42')),
    features: stroke('M52 73Q60 79 68 72', 3.5, ink),
    prop: group('l-shards', path('M7 14L12 7L20 11L14 21ZM100 97L110 93L114 104L106 106ZM8 102L14 94L21 99L16 105Z', limb) +
      path('M7 14L18 12L14 21ZM100 97L110 93L106 106ZM8 102L21 99L16 105Z', trim)),
  },
};
