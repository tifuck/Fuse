import { path, stroke, dot, group, at } from './drawing.js';

const body = 'var(--body)', limb = 'var(--limb)', trim = 'var(--trim)';
const edge = 'color-mix(in srgb,var(--ink) 32%,transparent)';
const carbon = '#151927', steel = '#dae7f4', ice = '#e1fcff';
const optic = (open, half, shut, happy) => group('m-optic', group('m-open', open) + group('m-half', half) +
  group('m-shut', shut) + group('m-happy', happy));

// Three 120° shells. In their seated position the inner arcs meet the 24-unit hub.
const plate = path('M23.627 35A42 42 0 0 1 96.373 35L80.785 44A24 24 0 0 0 39.215 44Z', body) +
  path('M23.627 35A42 42 0 0 1 96.373 35L90 34Q60 3 30 34Z', limb) +
  path('M27 37Q60 2 93 37L80.785 44A24 24 0 0 0 39.215 44Z', '#0807197a') +
  path('M32 30Q43 16 65 17Q46 20 39 28Z', '#ffffff65') +
  stroke('M40 42A25 25 0 0 1 80 42', 1.5, edge) + stroke('M50 30Q60 26 70 30', 3.5, trim);
const steam = path('M0 10C-1 3-11 6-9-2Q-8-7-4-6C-5-14 9-14 8-6C15-3 10 4 6 4Q2 4 0 10Z', '#b6d7e8') +
  path('M-7-1Q-7-6-2-5Q-2-13 5-9Q0-9 0-3Q-5-4-7-1Z', '#fff');

export const MACHINES = {
  cyborg: {
    name: 'Cipher', color: '#35436e', accent: '#62e8ff', trick: 'project', action: 'Project a cube', blink: 'wink', period: 4.6,
    body: 'M21 56Q14 33 30 22L44 16Q57 7 82 16Q100 22 98 49L96 76L103 89L79 97Q58 105 34 95L17 87L27 74Z',
    behind: dot(24, 61, 11, '#e39569') + dot(23, 61, 6, '#b85e51') + dot(21, 69, 3.5, '#ffda68') +
      stroke('M96 49V62', 17, carbon) + stroke('M100 51V60', 3, trim),
    detail: path('M17 87L25 70L60 84L96 70L103 89L79 97Q58 105 34 95Z', carbon) +
      path('M21 84L41 95L26 75ZM99 85L80 95L95 75Z', limb) +
      path('M26 51Q27 21 70 22L87 45L85 72Q76 95 57 95Q43 94 30 79Q24 73 26 51Z', '#df855b') +
      path('M28 58L30 40L61 26L80 41L74 78Q66 92 53 91Q35 85 30 74Z', '#ffbd86') +
      path('M65 24L84 19L96 33L97 66L87 82L68 92L72 79L61 65V46L69 36Z', carbon) +
      path('M70 26L84 22L94 34V60L84 76L74 79L64 64V47L73 37Z', '#465268') +
      path('M69 26L83 22L91 32L83 29L70 37Z', '#8293a9') + stroke('M78 80L88 72L92 65', 3, trim) +
      path('M25 56L16 40L9 41L21 25L14 24Q35 4 63 13L74 8L83 25L66 36L65 27L39 35L44 30L33 36Z', body) +
      path('M16 40Q40 16 74 15L66 25L40 34L44 30L33 36L25 56Z', '#0b112c80') +
      path('M21 29Q35 13 60 16L45 21L50 17Z', limb) + path('M41 30L74 10L78 18L63 26L66 21Z', trim) +
      dot(45, 55, 11.5, '#fff8e9') + stroke('M33 68H39', 4, '#fa8767') +
      group('cipher-brow', stroke('M35 43Q42 38 51 42', 4, carbon)) +
      dot(75, 55, 17, carbon) + dot(75, 55, 14, '#2677a6') +
      group('cipher-dial', dot(75, 55, 11, 'color-mix(in srgb,var(--trim) 64%,#85f4ff)') + stroke('M62 55A13 13 0 0 1 75 42M88 55A13 13 0 0 1 81 66', 2, ice)),
    features: path('M43 69Q51 74 65 71Q53 86 43 69Z', carbon) + path('M47 72Q54 74 62 72Q54 78 47 72Z', '#fff') +
      dot(68, 50, 2.4, ice),
    prop: group('cipher-projector', stroke('M46 108H74', 7, carbon) + stroke('M49 106H71', 3, trim) +
      path('M53 105L45 88H75L67 105Z', '#58e8ff64') + group('cipher-cube',
        path('M60 73L74 80V95L60 102L46 95V80Z', trim) + path('M60 87L74 80V95L60 102Z', '#1269af') +
        path('M46 80L60 87V102L46 95Z', '#169fd9') + stroke('M47 81L60 87L73 81M60 87V100', 1.8, ice))),
  },
  android: {
    name: 'Specter', color: '#414c68', accent: '#ff344a', trick: 'afterburn', action: 'Jet boost', blink: 'digital', period: 5.4,
    body: 'M13 51L21 36L47 22L73 22L99 36L107 51L101 72L79 89L60 94L41 89L19 72Z',
    behind: group('specter-left', path('M32 42L3 22L10 53L6 48L14 68L36 64Z', carbon) +
      path('M27 41L6 27L14 46Z', limb) + path('M8 31L13 50L19 52Z', trim)) +
      group('specter-right', path('M88 42L117 22L110 53L114 48L106 68L84 64Z', carbon) +
      path('M93 41L114 27L106 46Z', limb) + path('M112 31L107 50L101 52Z', trim)),
    detail: path('M13 51L22 36L60 45L98 36L107 51L101 72L79 89L60 94L41 89L19 72Z', carbon) +
      path('M21 36L47 22H73L92 33L69 26H51L37 37Z', limb) + path('M47 22H73L60 42Z', '#1014276b') +
      path('M29 33L48 23H65L49 26Z', edge) + path('M24 69L60 76L96 69L78 86L60 91L42 86Z', body) +
      path('M24 69L60 76L96 69L79 79L60 84L41 79Z', '#09152d75') +
      path('M16 58L36 76L20 70ZM104 58L84 76L100 70Z', limb) +
      path('M18 42L60 48L102 42L96 60Q60 81 24 60Z', '#090b18') +
      optic(path('M20 48L60 52L100 48L88 61L60 65L32 61Z', '#851836') +
        path('M19 48L60 52L101 48L89 57L60 61L31 57Z', trim) +
        group('specter-beam', path('M40 55L60 52L80 55L60 60Z', '#ffab92') + stroke('M54 55H66', 4, '#fff8e8')),
      stroke('M32 55H88', 4, trim), stroke('M40 57Q60 61 80 57', 3, trim),
      stroke('M35 51Q60 73 85 51', 7, trim) + stroke('M48 59Q60 64 72 59', 2, '#ffc0aa')),
    features: '',
    prop: group('specter-jets', path('M20 53L41 66L6 114ZM100 53L79 66L114 114Z', trim) +
      path('M22 57L36 66L13 99ZM98 57L84 66L107 99Z', '#ffb14e') +
      path('M23 57L33 63L18 85ZM97 57L87 63L102 85Z', '#fff6ce')),
  },
  core: {
    name: 'Axis', color: '#2d2d42', accent: '#ab69ff', trick: 'slingshot', action: 'Sling a moon', blink: 'soft', period: 5.8,
    body: 'M36 56A24 24 0 1 1 84 56A24 24 0 1 1 36 56Z',
    behind: group('axis-orbit', group('axis-plate axis-top', plate) + group('axis-plate axis-right', plate) + group('axis-plate axis-left', plate)),
    detail: dot(60, 56, 23, '#110f22') + dot(60, 56, 20, '#5228a0') + dot(60, 56, 18, '#291953') +
      optic(group('axis-iris', dot(60, 56, 16, trim) + dot(60, 56, 12.5, '#e0baff') + dot(60, 56, 9, '#370c78') +
        dot(54, 50, 4, '#fff') + dot(66, 61, 2.5, '#fff')),
      path('M44 56H76A16 16 0 0 1 44 56Z', trim) + path('M51 56H69A9 9 0 0 1 51 56Z', carbon),
      stroke('M48 56Q60 63 72 56', 4, trim), stroke('M48 60Q60 39 72 60', 8, trim) + stroke('M52 55Q60 45 68 55', 3, '#ffe9ff')),
    features: '',
    prop: group('axis-ring', stroke('M14 57C-21 94 137 67 103 38', 4, '#653dc8') +
      stroke('M14 57C-21 94 137 67 103 38', 2, '#f1cfff') +
      group('axis-moon', dot(0, 0, 8, '#ffae42') + dot(-2, -2, 5.5, '#ffe8a1') + dot(-4, -3, 1.6, '#fff'))),
  },
  mech: {
    name: 'Bastion', color: '#839db5', accent: '#ffba33', trick: 'ratchet', action: 'Tighten a bolt', blink: 'digital', period: 6.3,
    body: 'M19 43L29 24L42 18H78L91 24L101 43V78L83 97H37L19 78Z',
    behind: group('bastion-steam', at(13, 39, group('bastion-puff', steam)) + at(107, 39, group('bastion-puff', steam))) +
      stroke('M15 45V67M105 45V67', 17, carbon) + stroke('M15 45V67M105 45V67', 9, steel) +
      stroke('M15 44H20M100 44H105', 16, '#3a455b') + stroke('M13 43L15 45M107 43L105 45', 3, body) +
      group('bastion-sleeve', path('M4 60H29V90H12L4 82ZM116 60H91V90H108L116 82Z', carbon) +
        path('M3 62L7 58H25V66H3ZM117 62L113 58H95V66H117Z', limb) +
        path('M4 66L7 81L17 90H12L4 82ZM116 66L113 81L103 90H108L116 82Z', '#586882') +
        stroke('M9 72H18M9 79H18M102 72H111M102 79H111', 3, trim)),
    detail: path('M19 43L29 24L42 18H78L91 24L101 43L85 30H35Z', limb) +
      path('M19 43L27 34V70L41 90H79L93 70V34L101 43V78L83 97H37L19 78Z', '#0c223c8f') +
      path('M35 24L43 20H76L81 22H45Z', '#ffffffb0') +
      path('M40 23H80L73 34H47Z', '#324157') + group('bastion-gauge', stroke('M49 28H52M59 28H62M69 28H72', 3.5, trim)) +
      path('M24 47L31 37L60 40L89 37L96 47V66L82 76H38L24 66Z', '#44566e') +
      path('M27 47L33 40L60 45L87 40L93 47V63L82 71H38L27 63Z', '#111827') +
      stroke('M45 51V59M75 51V59', 19, '#463326') +
      path('M23 65L41 70H79L97 65V77H23Z', carbon) +
      group('bastion-jaw', path('M23 65L41 70H79L97 65V79L82 95H38L23 79Z', '#39495f') +
        path('M23 65L41 70H79L97 65V77L82 90H38L23 77Z', steel) +
        path('M23 65L41 70L46 90H38L23 77ZM97 65L79 70L74 90H82L97 77Z', body) +
        stroke('M32 77L36 81M88 77L84 81', 4, '#39495f') + stroke('M50 75Q60 82 70 75', 4, carbon)),
    features: '',
    prop: group('bastion-spanner', path('M52 80H68L76 94L68 108H52L44 94Z', carbon) + dot(60, 94, 10, trim) +
      group('bastion-turn', stroke('M60 94H101', 12, carbon) + stroke('M60 94H101', 8, steel) +
        dot(60, 94, 9, steel) + path('M54 94L57 89H63L66 94L63 99H57Z', '#4a6179') + dot(100, 94, 2.5, carbon))),
  },
};
