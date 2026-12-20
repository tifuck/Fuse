import { path, stroke, dot, group, at, eye } from './drawing.js';

const body = 'color-mix(in srgb,var(--body) 79%,#212332)', bevel = 'var(--limb)', trim = 'var(--trim)';
const black = '#060911', iron = '#202837', edge = '#a8bfd4', ice = '#e5fcff';
const optic = (open, half, shut) => group('m-optic', group('m-open', open) + group('m-half', half) + group('m-shut', shut));

// Each ceramic shell seats against a third of the 24-unit central void.
const plate = path('M21.9 36A44 44 0 0 1 98.1 36L80.8 46A24 24 0 0 0 39.2 46Z', black) +
  path('M21.9 36A44 44 0 0 1 98.1 36L87 39L69 30L48 32L33 42Z', body) +
  path('M22 36A44 44 0 0 1 89 25L61 18L40 25L34 35Z', bevel) +
  path('M25 31A44 44 0 0 1 70 15L49 18L38 23Z', '#c0bce0') +
  path('M27 37L50 23L76 22L60 25L40 37ZM60 28L86 28L98 36L74 32Z', '#090a17ba') +
  path('M39 42L52 33L71 34L54 36ZM78 36L88 40L83 42Z', trim);
const exhaust = path('M-4 2L-10-28L-3-17L-5-37L5-16L3-6L6-12L4 1Z', '#9eaecb91') +
  path('M-2 1L-5-17L-1-9L0-19L3-7L2 1Z', '#f5ecded6');

export const MACHINES = {
  cyborg: {
    name: 'Cipher', color: '#455368', accent: '#47ddff', trick: 'project', action: 'Target lock', blink: 'soft', period: 5.7,
    body: 'M24 51L23 28L32 15L48 8H74L91 19L97 41L92 72L88 90L71 106H46L28 91Z',
    behind: path('M8 72L34 61H90L113 71L101 92L115 99L75 112H40L5 100L17 91Z', black) +
      path('M8 72L26 68L33 93L47 107L22 96ZM112 71L91 69L84 94L71 108L99 94Z', body) +
      path('M8 72L26 65L29 70L14 76L23 95ZM112 71L101 90L105 75L93 70Z', edge) +
      path('M13 53L18 49L29 55L30 73L21 71L16 65Z', '#98604e') + path('M15 55L23 56L26 67L22 62L20 65Z', '#392432') +
      path('M91 42L101 39L104 44L100 67L90 74Z', iron) + path('M99 46L102 44L99 60L96 63Z', trim),
    detail: path('M23 34L38 21L74 25L86 62L88 90L71 106H46L28 91L24 64Z', '#392732') +
      path('M28 41L38 23L68 27L63 52L70 77L72 91L65 101H47L31 88L29 67Z', '#995e4b') +
      path('M30 42L35 28L60 25L66 34L59 49L51 43L40 42L36 39Z', '#cf8b65') +
      path('M30 42L35 28L51 27L37 31L35 37ZM38 38L58 35L48 38Z', '#f3be91') +
      path('M28 61L42 55L54 60L47 68L36 77L37 85L31 78Z', '#d18b65') +
      path('M28 60L35 57L44 61L32 65L33 72Z', '#f3be91') + path('M29 70L44 66L37 76L40 86L31 78Z', '#7f493e') +
      path('M48 69L61 65L69 75L65 89H48L40 79Z', '#ca8561') +
      path('M29 69L35 79L40 81L46 75L53 74L66 74L73 79L82 69L80 92L69 105H46L29 90Z', '#302632') +
      path('M31 77L38 83L41 90L42 84L47 91L62 89L67 97L63 101H48L33 89Z', '#75504b') +
      path('M46 93L56 92L53 97H47L43 91ZM42 79L49 76H64L69 79L61 78L51 79Z', '#c58a69') +
      path('M42 80L53 78H65L70 82L56 81L44 83ZM35 83L38 92L35 90ZM39 87L42 95L40 94ZM44 93L47 99L44 98ZM55 102L58 97L57 102ZM59 103L61 99L61 102ZM63 101L66 96L66 99ZM31 78L33 87L31 85Z', black) +
      path('M48 82L64 81L61 85L51 86Z', '#ac725c') + path('M48 82H61L53 84Z', '#ebad82') +
      path('M55 49L60 45L65 67L59 73H52L48 69Z', '#6e3e38') + path('M56 52L58 58L57 68L49 69Z', '#efb886') +
      path('M48 69L55 71L62 67L65 70L57 74L51 72ZM49 71L40 79L45 72Z', '#35232c') +
      path('M21 24L31 22L27 18L40 16L35 12L52 11L46 7L76 9L87 17L75 30L52 25L37 26L31 34L26 56L22 44Z', black) +
      path('M22 32L31 20L39 19L32 15L63 10L52 16L73 14L69 20L39 22L28 33L24 48Z', body) +
      path('M22 33L29 21L41 18L31 23ZM35 18L49 10L63 10L48 13ZM25 39L32 32L28 42Z', edge) +
      path('M29 46L38 42L57 49L54 60L44 62L30 57L34 53Z', '#31202a') +
      path('M41 31L45 37L39 53L38 64L33 72L36 58Z', '#8d433a') + path('M43 33L42 46L39 50ZM37 60L39 61L34 70Z', '#ffd4a9') +
      group('cipher-brow', path('M28 45L37 40L52 47L56 44L58 54L40 48L33 49Z', black)) +
      path('M73 11L89 16L98 33L95 63L90 90L70 106L74 90L65 74L61 54L65 47L58 37L62 23Z', black) +
      path('M73 11L89 18L97 32L92 50L82 39L67 45L61 36Z', body) +
      path('M73 11L89 18L97 32L86 22L70 21L63 34Z', edge) + path('M68 39L75 24L86 24L92 39L81 33Z', iron) +
      path('M63 36L72 16L68 33L79 30L69 37ZM94 36L98 33L95 51L91 55Z', bevel) +
      path('M65 65L76 69L95 57L89 84L73 100L77 84Z', body) +
      path('M65 65L77 68L95 57L89 65L75 73ZM86 82L92 72L89 87L72 102Z', bevel) +
      path('M69 72L77 75L91 66L85 81L77 88L82 79Z', iron) + path('M75 77L90 68L86 75L80 79Z', trim) +
      dot(75, 54, 14, black) + group('cipher-dial', stroke('M63 54A12 12 0 0 1 76 42M87 54A12 12 0 0 1 78 65', 2, bevel) +
        stroke('M63 56L64 59M84 46L86 49', 2, trim)),
    eyes: eye(path('M34 50L48 52L53 56H41Z', '#e9d2bb') + dot(44, 53, 3.4, black) + path('M44 52H46L44 54Z', ice),
      path('M36 53L52 56L42 57Z', '#eacbb6') + path('M42 53H47L45 57H43Z', black), path('M34 52L54 55L47 57L39 56Z', black)) +
      eye(group('cipher-lens', dot(75, 54, 8, '#164b6b') + dot(75, 54, 6.5, trim) + dot(75, 54, 3.4, ice) +
        path('M59 55L72 53L94 52L78 55Z', ice)), path('M66 55L73 51H82L77 56H68Z', trim), path('M69 55L82 53L78 55Z', trim)),
    features: path('M60 47L78 37L92 42L84 43L62 52Z', iron) + path('M61 47L78 37L85 39L74 42Z', bevel) +
      path('M71 47L92 40L81 46Z', trim),
    prop: group('cipher-lock', path('M46 45V34L55 25H66L57 28L49 36ZM84 25H95L104 34V45L101 36L93 28ZM46 63L49 72L57 80L66 83H55L46 74ZM84 83L93 80L101 72L104 63V74L95 83Z', trim) +
      group('cipher-scan', path('M26 54L75 52L114 54L75 56Z', trim) + path('M44 54L75 53L102 54L75 55Z', ice))),
  },
  android: {
    name: 'Specter', color: '#36405a', accent: '#ff1c35', trick: 'afterburn', action: 'Afterburn', blink: 'digital', period: 5.4,
    body: 'M12 43L29 26L49 17H71L91 26L108 43L102 67L84 89L60 101L36 89L18 67Z',
    behind: group('specter-left', path('M1 15L41 40L29 87L9 64L4 42L16 51Z', black) +
      path('M1 15L35 34L25 49L17 45ZM4 42L23 59L26 79L11 62Z', body) +
      path('M1 15L30 30L25 34ZM4 42L17 55L12 54Z', edge) + path('M7 24L23 44L18 42Z', trim)) +
      group('specter-right', path('M119 15L79 40L91 87L111 64L116 42L104 51Z', black) +
      path('M119 15L85 34L95 49L103 45ZM116 42L97 59L94 79L109 62Z', body) +
      path('M119 15L90 30L95 34ZM116 42L103 55L108 54Z', edge) + path('M113 24L97 44L102 42Z', trim)),
    detail: path('M12 43L29 26L49 17H71L91 26L108 43L60 53Z', '#101829') +
      path('M14 40L29 27L49 17H71L94 29L76 24L60 46L35 32Z', body) +
      path('M24 34L47 18L69 17L53 21L42 30L60 45L34 35Z', bevel) +
      path('M17 38L32 25L50 17H68L49 20L37 25ZM60 45L77 24L66 43Z', edge) +
      path('M12 40L60 49L108 40L102 68L84 89L60 101L36 89L18 68Z', black) +
      path('M13 39L43 47L55 51L23 46ZM107 39L77 47L65 51L97 46Z', bevel) +
      path('M17 58L40 70L60 73L80 70L103 58L87 84L60 99L33 84Z', body) +
      path('M17 58L49 70L60 69L71 70L103 58L80 76L60 90L40 76Z', '#151b2c') +
      path('M17 58L39 69L47 84L31 75ZM103 58L81 69L73 84L89 75Z', bevel) +
      path('M17 58L39 69L33 69ZM103 58L81 69L87 69ZM46 88L60 96L76 90L60 99Z', edge) +
      path('M27 67L44 77L38 77ZM93 67L76 77L82 77ZM45 70L60 67L75 70L60 93Z', black) +
      path('M47 70L60 67L57 84ZM60 67L73 70L63 72Z', body) +
      optic(path('M12 46L60 54L108 46L88 62L60 67L32 62Z', '#660d26') +
        path('M10 44L60 53L110 44L91 56L60 62L29 56Z', trim) + path('M22 48L60 54L98 48L60 58Z', '#ff8271') +
        group('specter-beam', path('M42 56L60 53L78 56L60 59Z', '#fff7d9')),
      path('M18 49L60 55L102 49L60 59Z', trim), path('M39 54L60 56L81 54L60 57Z', trim)),
    features: '',
    prop: group('specter-jets', path('M16 55L32 72L3 113L11 84L4 90ZM104 55L88 72L117 113L109 84L116 90Z', '#a70c32') +
      path('M16 55L28 73L5 103ZM104 55L92 73L115 103Z', trim) + path('M16 56L23 67L10 89ZM104 56L97 67L110 89Z', '#ffdecc')),
  },
  core: {
    name: 'Axis', color: '#35334d', accent: '#ac64ff', trick: 'slingshot', action: 'Collapse field', blink: 'soft', period: 5.8,
    body: 'M36 58A24 24 0 1 1 84 58A24 24 0 1 1 36 58Z',
    behind: group('axis-orbit', group('axis-plate axis-top', plate) +
      group('axis-right', group('axis-plate', plate)) + group('axis-left', group('axis-plate', plate))),
    detail: dot(60, 58, 24, '#170e2a') + dot(60, 58, 21.5, '#03020a') +
      path('M37 57A23 23 0 0 1 69 37L53 38L43 46ZM83 59A23 23 0 0 1 51 79L67 78L77 69Z', trim) +
      path('M40 58L56 52L60 35L64 54L80 58L64 62L60 81L56 64Z', '#3e136e') +
      optic(group('axis-iris', path('M60 33L70 57L60 83L50 59Z', '#7027be') + path('M60 32L67 57L60 84L53 59Z', trim) +
        path('M60 35L63 60L60 81L57 56Z', '#fceeff')),
      path('M60 37L63 58L60 79L57 58Z', trim), path('M60 44L61 58L60 72L59 58Z', trim)),
    features: '',
    prop: group('axis-field', path('M4 56A56 56 0 0 1 98 17Q36-10 4 56ZM116 60A56 56 0 0 1 22 99Q84 126 116 60Z', trim) +
      path('M6 45L18 26L37 13L20 30ZM114 71L102 90L83 103L100 86Z', '#e6cfff')),
  },
  mech: {
    name: 'Bastion', color: '#556270', accent: '#ff9d22', trick: 'ratchet', action: 'Siege lock', blink: 'soft', period: 6.3,
    body: 'M17 42L30 20L44 13H76L90 20L103 42V76L84 99L72 106H48L36 99L17 76Z',
    behind: group('bastion-steam', at(14, 41, group('bastion-puff', exhaust)) + at(106, 41, group('bastion-puff', exhaust))) +
      path('M7 38L23 31L31 82H89L97 31L113 38V67L118 93L99 102L78 93H42L21 102L2 93L7 67Z', black) +
      path('M6 38L22 31L25 57L7 54ZM114 38L98 31L95 57L113 54Z', body) +
      path('M6 38L22 31L19 36L6 42ZM114 38L98 31L101 36L114 42ZM10 55H17V76H10ZM110 55H103V76H110Z', edge) +
      path('M9 44L19 40V49L9 51ZM111 44L101 40V49L111 51Z', black) +
      group('bastion-sleeve', path('M2 69L11 63L31 69L38 97L15 101L2 93ZM118 69L109 63L89 69L82 97L105 101L118 93Z', iron) +
        path('M2 69L11 63L27 68L25 93L11 94L2 88ZM118 69L109 63L93 68L95 93L109 94L118 88Z', body) +
        path('M2 69L11 63L28 68L11 67L2 75ZM118 69L109 63L92 68L109 67L118 75Z', edge) +
        path('M6 75L11 71L21 73L25 90L11 89L6 85ZM114 75L109 71L99 73L95 90L109 89L114 85Z', black) +
        path('M9 75L20 77V80L9 78ZM10 82L21 84V87L10 85ZM111 75L100 77V80L111 78ZM110 82L99 84V87L110 85Z', trim)),
    detail: path('M17 42L30 20L44 13H76L90 20L103 42L60 59Z', iron) +
      path('M17 42L30 20L44 13H76L90 20L103 42L79 29H41Z', bevel) +
      path('M21 35L30 20L44 13H76L86 18L41 17L32 23Z', edge) +
      path('M35 21L45 14H75L85 21L80 36L60 45L40 36Z', black) +
      path('M39 22L47 14H73L81 22L75 32L60 38L45 32Z', body) +
      path('M47 14H73L77 18L47 17L41 22ZM28 30L43 34L52 42L32 36ZM92 30L77 34L68 42L88 36Z', '#bcc9cf') +
      path('M43 23H77L72 30H48Z', iron) + group('bastion-gauge', path('M47 24H54V28H49ZM57 24H63V28H57ZM66 24H73L71 28H66Z', trim)) +
      path('M17 42L30 30L52 41L60 46L68 41L90 30L103 42L96 74L83 96L71 105H49L37 96L24 74Z', black) +
      path('M17 42L29 31L55 43L60 50L65 43L91 31L103 42L84 39L60 54L36 39Z', body) +
      path('M17 42L29 31L55 43L30 35ZM103 42L91 31L65 43L90 35Z', edge) +
      path('M25 45L55 53L52 63L31 60ZM95 45L65 53L68 63L89 60Z', '#5d2a14') +
      path('M18 44L29 63L47 68L39 93L22 78ZM102 44L91 63L73 68L81 93L98 78Z', body) +
      path('M18 44L29 63L47 68L35 71L25 66ZM102 44L91 63L73 68L85 71L95 66Z', bevel) +
      path('M25 67L36 75L38 88L26 77ZM95 67L84 75L82 88L94 77Z', iron) +
      group('bastion-jaw', path('M34 87L42 71L60 61L78 71L86 87L74 104H46Z', iron) +
        path('M34 87L42 70L60 61L78 70L86 87L74 99H46Z', body) +
        path('M34 87L42 70L60 61L78 70L86 87L75 74L60 67L45 74ZM43 95H77L74 99H46Z', edge) +
        path('M41 84L46 74L60 68L74 74L79 84L73 93H47Z', black) +
        path('M47 73L50 71L53 94H49ZM55 70L58 68V94H55ZM62 68L65 70V94H62ZM70 71L73 73L71 94H67Z', bevel)),
    eyes: eye(path('M28 48L53 54L50 60L35 57Z', trim) + path('M32 50L51 55L43 57Z', '#fff5ad'),
      path('M31 52L52 56L49 59L36 56Z', trim), path('M33 54L51 58L38 57Z', trim)) +
      eye(path('M92 48L67 54L70 60L85 57Z', trim) + path('M88 50L69 55L77 57Z', '#fff5ad'),
        path('M89 52L68 56L71 59L84 56Z', trim), path('M87 54L69 58L82 57Z', trim)),
    features: '',
    prop: group('bastion-ram', path('M3 74L14 68L35 81L42 109H22L4 97ZM117 74L106 68L85 81L78 109H98L116 97Z', black) +
      path('M4 76L14 69L32 81L37 101L19 98L7 91ZM116 76L106 69L88 81L83 101L101 98L113 91Z', body) +
      path('M4 76L14 69L32 81L15 76L8 80ZM116 76L106 69L88 81L105 76L112 80Z', edge) +
      path('M9 82L18 79L30 87L33 97L18 93L9 89ZM111 82L102 79L90 87L87 97L102 93L111 89Z', iron) +
      group('bastion-heat', path('M12 84L20 83L24 91L16 89ZM24 85L29 88L31 94L27 93ZM108 84L100 83L96 91L104 89ZM96 85L91 88L89 94L93 93Z', trim))),
  },
};
