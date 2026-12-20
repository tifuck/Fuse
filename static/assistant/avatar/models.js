import { LEGENDS } from './legends.js';
import { WILDS } from './wilds.js';
import { MACHINES } from './machines.js';
import { VOID } from './singularity.js';

// Saved profiles and previously shared choices use the v1 keys. A style no
// longer selects an art engine. Every character belongs to the same cast.
export const STYLES = ['dot', 'cube', 'bit', 'bitpunk', 'punk', 'ansi', 'typeset', 'unicode', 'story'];
export const MOTIONS = [['lively', 'Playful'], ['calm', 'Quiet'], ['still', 'Still']];
export const ACCESSORIES = [
  ['none', 'Bare'], ['beanie', 'Beanie'], ['cap', 'Cap'], ['crown', 'Crown'], ['bow', 'Bow'],
  ['headphones', 'Headphones'], ['glasses', 'Specs'], ['shades', 'Shades'], ['scarf', 'Scarf'],
  ['flower', 'Daisy'], ['party', 'Party hat'],
];
export const PALETTES = [
  ['natural', 'Original'], ['ink', 'Midnight', '#47455f'], ['mint', 'Lagoon', '#51dbba'],
  ['peach', 'Tangerine', '#ff9252'], ['berry', 'Guava', '#ff789b'], ['sky', 'Pool', '#71c2ff'],
  ['lemon', 'Yolk', '#ffd24a'], ['lilac', 'Iris', '#ad98ff'], ['cocoa', 'Toffee', '#d6996d'],
  ['slate', 'Mist', '#9badc4'], ['snow', 'Porcelain', '#f4f1e8'], ['custom', 'Mix your own'],
];
export const FAVORITES = {
  animals: ['cat', 'fox', 'bunny', 'frog', 'penguin', 'ghost', 'robot', 'axolotl'], styles: ['story'],
};
export const NAMES = [
  'Pip', 'Mochi', 'Bean', 'Pebble', 'Biscuit', 'Noodle', 'Waffle', 'Juniper', 'Tofu', 'Maple',
  'Dumpling', 'Pickle', 'Clover', 'Button', 'Sprout', 'Nugget', 'Olive', 'Peanut', 'Ziggy', 'Bubbles',
  'Cocoa', 'Fig', 'Hazel', 'Luna', 'Miso', 'Nori', 'Poppy', 'Quill', 'Rolo', 'Sushi',
  'Taffy', 'Udon', 'Wren', 'Yuzu', 'Kiwi', 'Basil', 'Pudding', 'Marble', 'Comet', 'Toast',
];

// 120-unit stage. The body, appendages and markings are separate cels. The
// common face line (y=56) and wrist positions let the cast exchange props.
const form = (name, color, trick, blink, period, body, parts = '', marks = '') => ({ name, color, trick, blink, period, body, parts, marks });
export const VANGUARD = { ...LEGENDS, ...WILDS, ...MACHINES, void: VOID };
export const ANIMALS = {
  cat: form('Kip', '#ffab59', 'yarn', 'wink', 5.1,
    'M16 66Q15 52 20 23Q21 13 31 18L49 29Q60 27 72 29L91 18Q101 13 101 25L105 63C109 106 13 107 16 66Z', '',
    'M48 29L52 40L56 28M63 28L68 39L73 29'),
  fox: form('Flick', '#ff804c', 'firefly', 'double', 4.7,
    'M17 49L12 20Q11 12 20 15L46 28Q59 23 75 28L100 15Q109 12 108 21L102 50L111 66Q113 71 106 74Q61 112 13 74Q7 71 10 66Z', '',
    'M12 69Q33 64 60 82Q85 64 108 69L108 95H12Z'),
  bear: form('Cub', '#d99d74', 'book', 'drowsy', 6.5,
    'M17 65C17 13 102 13 103 65C105 104 15 105 17 65Z', 'M41 31A16 16 0 1 0 21 50ZM79 31A16 16 0 1 1 99 50Z'),
  panda: form('Bao', '#d8d9ff', 'nap', 'drowsy', 5.9,
    'M16 62C20 12 97 12 104 62Q109 96 60 96Q11 96 16 62Z', 'M43 31A18 18 0 1 0 21 52ZM77 31A18 18 0 1 1 99 52Z',
    'M25 55C29 29 59 27 58 53C57 79 20 84 25 55ZM95 55C91 29 61 27 62 53C63 79 100 84 95 55Z'),
  pup: form('Biscuit', '#ffcf85', 'ball', 'sunny', 3.7,
    'M21 56Q21 23 57 23Q97 23 99 56L96 79Q92 96 60 96Q28 96 24 79Z', 'M40 28C12 14 -4 63 14 68Q30 71 40 28ZM80 28C108 14 124 63 106 68Q90 71 80 28Z'),
  mouse: form('Pip', '#b0aeef', 'sniff', 'double', 3.1,
    'M22 67Q21 34 60 30Q97 32 98 67Q98 95 60 95Q22 95 22 67Z', 'M44 31A20 20 0 1 0 26 53ZM76 31A20 20 0 1 1 94 53Z'),
  frog: form('Puddle', '#92df69', 'bubble', 'sunny', 4,
    'M12 65Q12 52 21 44C16 15 49 11 56 32H64C74 10 103 16 99 44Q108 51 108 65Q108 94 60 94Q12 94 12 65Z', '',
    'M29 34Q34 25 42 33Q36 31 29 34ZM78 33Q86 25 91 34Q84 31 78 33Z'),
  penguin: form('Skate', '#7293ff', 'slide', 'soft', 4.9,
    'M24 56C27 6 93 6 96 56L99 75Q98 98 60 98Q22 98 21 75Z', '',
    'M60 44C31 19 25 58 32 76C39 96 81 96 88 76C95 58 89 19 60 44Z'),
  ghost: form('Wisp', '#b8abff', 'nap', 'drowsy', 6.2,
    'M16 59C16 35 33 17 59 17C87 17 103 36 103 61C103 75 109 78 109 87C109 98 96 103 87 96C82 92 79 92 74 97C66 105 54 105 46 97C41 92 38 92 33 96C23 104 10 98 10 87C10 79 16 74 16 59Z'),
  robot: form('Socket', '#68decd', 'scan', 'digital', 4.2,
    'M35 26H85Q104 26 104 46V74Q104 93 85 93H35Q16 93 16 74V46Q16 26 35 26Z',
    'M57 28V17A7 7 0 1 1 63 17V28ZM19 49H12Q7 49 7 56V65Q7 72 19 72ZM101 49H108Q113 49 113 56V65Q113 72 101 72Z', 'M39 36H81Q95 36 95 55Q95 74 81 74H39Q25 74 25 55Q25 36 39 36Z'),
  chick: form('Yolk', '#ffd650', 'peck', 'double', 3.4,
    'M20 62C21 13 99 13 100 62C101 107 19 107 20 62Z', 'M55 31Q35 4 58 17Q86 3 66 31Z'),
  owl: form('Hoot', '#cca782', 'book', 'soft', 6.8,
    'M21 21Q46 32 60 29Q76 32 99 21V64Q100 96 60 96Q20 96 21 64Z', '',
    'M26 42Q39 31 60 44Q81 31 94 42V69Q80 80 60 68Q40 80 26 69Z'),
  bunny: form('Hop', '#ff9fbb', 'hop', 'double', 3.9,
    'M18 68C18 23 102 23 102 68C102 105 18 105 18 68Z',
    'M39 45C5 1 43 -14 55 40ZM65 40C68 -10 107 -5 81 45Z'),
  cow: form('Moo', '#ffe2ad', 'sniff', 'drowsy', 5.7,
    'M24 57Q24 26 60 26Q96 26 96 57L100 76Q97 96 60 96Q23 96 20 76Z', 'M39 31Q19 11 22 35Q0 32 11 49Q24 57 39 31ZM81 31Q101 11 98 35Q120 32 109 49Q96 57 81 31Z', 'M22 36Q54 60 65 22H22ZM45 74A15 9 0 1 0 75 74A15 9 0 1 0 45 74Z'),
  pig: form('Chop', '#ff8eaf', 'sniff', 'sunny', 4.6,
    'M16 63C16 14 104 14 104 63C104 108 16 108 16 63Z', 'M42 31Q9 4 19 48ZM78 31Q111 4 101 48Z', 'M46 74A14 9 0 1 0 74 74A14 9 0 1 0 46 74Z'),
  octopus: form('Inky', '#ff8490', 'ball', 'wink', 4.4,
    'M20 58C16 10 103 10 100 58C100 76 119 74 113 86Q107 97 91 86Q78 107 60 90Q42 107 29 86Q13 97 7 86C1 74 20 76 20 58Z', '', 'M30 38A5 4 0 1 0 40 38A5 4 0 1 0 30 38M42 31A3 2.5 0 1 0 48 31A3 2.5 0 1 0 42 31'),
  bat: form('Echo', '#9c8adb', 'firefly', 'digital', 5.3,
    'M26 28Q26 12 46 34H74Q94 12 94 28V65Q95 96 60 96Q25 96 26 65Z', 'M33 60Q20 40 3 44L10 75Q22 66 35 85ZM87 60Q100 40 117 44L110 75Q98 66 85 85Z'),
  lizard: form('Zip', '#95d25c', 'peck', 'wink', 3.6,
    'M16 57Q14 25 39 31Q60 36 81 31Q106 25 104 57C104 102 16 102 16 57Z', 'M82 72C111 103 115 64 103 70Q109 52 118 69C124 97 99 108 77 85Z'),
  snake: form('Coil', '#77d6aa', 'bubble', 'digital', 5.8,
    'M18 57C18 14 99 15 99 55Q100 73 84 79Q99 89 108 73C114 103 68 108 41 89Q18 77 18 57Z'),
  koala: form('Gum', '#aabfda', 'nap', 'drowsy', 6.9,
    'M22 64C22 15 98 15 98 64Q98 95 60 95Q22 95 22 64Z', 'M37 39C22 2 -15 49 24 61ZM83 39C98 2 135 49 96 61Z'),
  raccoon: form('Bandit', '#96b3d6', 'scan', 'wink', 4.1,
    'M15 62Q16 25 60 26Q104 25 105 62Q96 92 60 95Q24 92 15 62Z', 'M41 31Q11 1 20 50ZM79 31Q109 1 100 50Z', 'M11 40Q40 32 60 41Q80 32 109 40L101 66Q79 77 60 70Q41 77 19 66Z'),
  tiger: form('Stripe', '#ffad42', 'yarn', 'soft', 5.6,
    'M18 61Q18 25 60 25Q102 25 102 61Q102 94 60 94Q18 94 18 61Z', 'M41 30A15 15 0 1 0 23 48ZM79 30A15 15 0 1 1 97 48Z', 'M51 24L60 41L69 24M16 47L32 54L16 59M104 47L88 54L104 59'),
  lion: form('Roar', '#ffb23e', 'hop', 'soft', 5.4,
    'M60 21Q74 5 86 24Q108 19 104 42Q121 55 105 71Q112 93 87 90Q72 106 60 95Q45 106 33 90Q8 93 15 71Q-1 55 16 42Q12 19 34 24Q46 5 60 21Z', '', 'M25 58C25 16 95 16 95 58C95 99 25 99 25 58Z'),
  monkey: form('Flip', '#d5a683', 'ball', 'wink', 3.8,
    'M22 57Q20 28 54 25L70 16L69 26Q100 29 98 57Q101 95 60 95Q19 95 22 57Z', 'M26 38A17 17 0 0 0 26 72ZM94 38A17 17 0 0 1 94 72Z', 'M60 43C17 5 12 99 60 83C108 99 103 5 60 43Z'),
  sheep: form('Floss', '#f4ecdc', 'nap', 'drowsy', 6.4,
    'M14 49Q6 28 32 30Q36 10 59 20Q81 6 89 29Q114 27 105 49Q123 67 102 76Q98 100 76 91Q60 105 44 91Q19 100 18 76Q-3 67 14 49Z'),
  duck: form('Float', '#ffe46c', 'slide', 'sunny', 4.3,
    'M24 55C24 10 94 11 95 57Q95 71 109 64Q110 96 63 96Q16 96 24 55Z'),
  whale: form('Blue', '#6dc1fc', 'bubble', 'soft', 6.1,
    'M12 65Q15 26 53 25Q90 26 95 68L107 76Q92 101 40 93Q11 88 12 65Z', 'M85 75Q109 71 96 47Q111 45 110 57L118 52Q124 81 92 80Z', 'M19 42Q25 28 41 30Q30 33 19 42Z'),
  turtle: form('Moss', '#78cf80', 'book', 'soft', 6.7,
    'M19 61C19 19 101 19 101 61C101 104 19 104 19 61Z', 'M9 70C9 5 111 5 111 70Q104 82 93 78L27 78Q16 82 9 70Z', 'M53 34L60 30L67 34L66 40L60 43L54 40ZM36 35L45 33L47 39L40 42ZM84 35L75 33L73 39L80 42Z'),
  dino: form('Rex', '#97dc6d', 'hop', 'double', 5,
    'M18 65Q16 25 60 25Q104 25 102 65Q103 96 60 95Q17 96 18 65Z', 'M31 33L36 14L47 24L60 8L71 25L84 13L90 33Z'),
  axolotl: form('Bloom', '#ff90b7', 'firefly', 'sunny', 5.2,
    'M19 62C19 20 101 20 101 62C101 103 19 103 19 62Z', 'M30 46C17 9 -2 22 13 43C-5 38 -2 64 13 61C-1 87 23 88 31 70ZM90 46C103 9 122 22 107 43C125 38 122 64 107 61C121 87 97 88 89 70Z'),
  ...VANGUARD,
};
