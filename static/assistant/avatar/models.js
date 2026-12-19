// Avatar models: one grid per animal drives every grid style (dot, cube, bit,
// bitpunk, punk, ansi); text lines drive typeset and unicode. Ids here must
// match catalog.json (tests/js/assistant_avatar.test.cjs checks it).
//
// Grid codes: X body, S secondary, I inner, d dim, N nose, F feet, B beak,
// . empty. Eyes are 2x2 holes: e = [leftCol, rightCol, row]. m = mouth centre
// [x, y, widthInCells] in cell units (null: beak only). a = anchors
// {t: hat [col, row], n: neck [col, row], s: side item [col, row]}; missing
// anchors are derived from the grid. c = [body, secondary, inner, nose, feet,
// beak]. keep: the Dot style keeps the body colour (else it uses the theme's). t / u: typeset / unicode lines; {e} eye, {m} mouth, a pair of ¦
// marks a run drawn in the body colour.

export const STYLES = [
  ['dot', 'Dot'], ['cube', 'Cube'], ['bit', 'Bit'], ['bitpunk', 'Bit punk'],
  ['punk', 'Punk'], ['ansi', 'ANSI'], ['typeset', 'Typeset'], ['unicode', 'Unicode'], ['story', 'Storybook'],
];

export const MOTIONS = [['lively', 'Lively'], ['calm', 'Calm'], ['still', 'Still']];

export const ANIMALS = {
  cat: { e: [3, 10, 5], m: [7.5, 10], c: ['#ffb36b', '#e0782e', '#ff9fc0'], g: [
    'X.............X', 'XI...........IX', 'XXI.XXXXXXX.IXX', 'XXXXXSXSXSXXXXX', 'XXXXXXXXXXXXXXX',
    'XXX..XXXXX..XXX', 'XXX..XXXXX..XXX', 'XXXXXXXXXXXXXXX', 'XXXXXXXNXXXXXXX', '.XXXXXXXXXXXXX.',
    '..XXXXXXXXXXX..', '....XXXXXXX....'],
    t: [' /\\_/\\ ', '( {e}.{e} )', ' > {m} < '], u: ['▲     ▲', '( {e}·{e} )', ' ╰ {m} ╯ '] },
  fox: { keep: 1, e: [3, 10, 5], m: [7.5, 11], c: ['#ff9a3d', '#5b3a2a', '#fff4e6'], g: [
    'S.............S', 'SS...........SS', 'XIX.........XIX', 'XXXXXXXXXXXXXXX', 'XXXXXXXXXXXXXXX',
    'XXX..XXXXX..XXX', 'XXX..XXXXX..XXX', 'IIXXXXXXXXXXXII', '.IIIIXXXXXIIII.', '..IIIIINIIIII..',
    '...IIIIIIIII...', '.....IIIII.....'],
    t: ['/\\     /\\', '\\ {e} {e} /', ' \\ {m} / ', '  \\_/  '], u: ['◣     ◢', '╲ {e} {e} ╱', ' ╲ {m} ╱ ', '  ╲▾╱  '] },
  bear: { e: [3, 10, 5], m: [7.5, 10], c: ['#b07a4f', '#8a5a3c', '#f3d6b0', '#3a2a22'], g: [
    '.XXX.......XXX.', 'XXIXX.....XXIXX', 'XXXXXXXXXXXXXXX', 'XXXXXXXXXXXXXXX', 'XXXXXXXXXXXXXXX',
    'XXX..XXXXX..XXX', 'XXX..XXXXX..XXX', 'XXXXXIIIIIXXXXX', 'XXXXIIINIIIXXXX', '.XXXXIIIIIXXXX.',
    '..XXXXXXXXXXX..', '....XXXXXXX....'],
    t: [' n___n ', '( {e} {e} )', '(  {m}  )', ' "---" '], u: ['ᐡ     ᐡ', 'ʕ {e}ᴥ{e} ʔ', ' ╰ {m} ╯ '] },
  panda: { e: [3, 10, 5], m: [7.5, 10], c: ['#ecebf2', '#3a3846', '#ff9fc0'], g: [
    '.SSS.......SSS.', 'SSSSS.....SSSSS', 'XXXXXXXXXXXXXXX', 'XXXXXXXXXXXXXXX', 'XXSSSXXXXXSSSXX',
    'XSS..SXXXS..SSX', 'XSS..SXXXS..SSX', 'XXSSSXXXXXSSSXX', 'XXXXXXXNXXXXXXX', '.XXXXXXXXXXXXX.',
    '..XXXXXXXXXXX..', '....XXXXXXX....'],
    t: ['@@     @@', '(@{e}) (@{e})', '(   {m}   )'], u: ['●     ●', '(◖{e} {e}◗)', ' ╰ {m} ╯ '] },
  pup: { e: [4, 9, 4], m: [7.5, 10], c: ['#f3e2c7', '#c8946a', '#ff8fa3'], g: [
    '....XXXXXXX....', '..XXXXXXXXXXX..', '.SSXXXXXXXXXSS.', 'SSSXXXXXXXXXSSS', 'SSSX..XXX..XSSS',
    'SSSX..XXX..XSSS', 'SSSXXXXXXXXXSSS', '.SSXXXNNNXXXSS.', '.SSXXXXNXXXXSS.', '..SXXXXXXXXXS..',
    '....XXXXXXX....', '.....XXXXX.....'],
    t: [' ___ ___ ', '(  {e} {e}  )', ' \\  {m}  / ', '  \\___/  '], u: ['╭─╮   ╭─╮', '│ {e} ▾ {e} │', '╰╮ {m} ╭╯', '  ╰───╯  '] },
  mouse: { e: [4, 9, 5], m: [7.5, 10], c: ['#c9cbd6', '#a9abbb', '#ffaec4', '#ff8fb1'], g: [
    '.SSS.......SSS.', 'SSIIS.....SIISS', 'SSIIS.....SIISS', '.SSSS.....SSSS.', '..XXXXXXXXXXX..',
    '.XXX..XXX..XXX.', '.XXX..XXX..XXX.', '.XXXXXXXXXXXXX.', '..XXXXXNXXXXX..', '...XXXXXXXXX...',
    '.....XXXXX.....', '......XXX......'],
    t: ['()     ()', ' ( {e}.{e} ) ', '  ( {m} )~ '], u: ['◖◗     ◖◗', ' ( {e}·{e} ) ', '  ╰ {m} ╯~'] },
  frog: { keep: 1, a: { t: [7, 0] }, e: [3, 10, 1], m: [7.5, 6.5, 5], c: ['#7fdc8c', '#4fb36a', '#ff9fc0'], g: [
    '..XXX.....XXX..', '.XX..X...X..XX.', '.XX..XXXXX..XX.', 'XXXXXXXXXXXXXXX', 'XXXXXXXXXXXXXXX',
    'XIIXXXXXXXXXIIX', 'XXXXXXXXXXXXXXX', 'XXXXXXXXXXXXXXX', '.XXXXXXXXXXXXX.', '..XXXXXXXXXXX..',
    '.SS.........SS.'],
    t: [' ({e})_({e}) ', '(  {m}{m}{m}  )', ' ^^     ^^ '], u: [' ({e})‿({e}) ', '(  {m}{m}{m}  )', ' ◡◡     ◡◡ '] },
  penguin: { keep: 1, e: [4, 9, 3], m: null, c: ['#46506e', '#2f3650', '#f6f6fa', '#2b2a33', '#ff9a3d', '#ffb347'], a: { n: [7, 9] }, g: [
    '.....XXXXX.....', '...XXXXXXXXX...', '..XXIIIIIIIXX..', '.XXI..III..IXX.', '.XXI..III..IXX.',
    '.XXIIIBBBIIIXX.', 'XXXIIIIBIIIIXXX', 'XXXIIIIIIIIIXXX', 'XXXIIIIIIIIIXXX', '.XXIIIIIIIIIXX.',
    '..XXIIIIIIIXX..', '...XXXXXXXXX...', '....FF...FF....'],
    t: ['  .---.  ', ' ( {e}v{e} ) ', '/(     )\\', '  ^^ ^^  '], u: ['  ╭───╮  ', ' ( {e}▾{e} ) ', '╱(     )╲', '  ◢◣ ◢◣  '] },
  ghost: { e: [4, 9, 4], m: [7.5, 6.5], c: ['#eef0fb', '#8a8fa0', '#ff9fc0'], a: { n: [7, 10] }, g: [
    '.....XXXXX.....', '...XXXXXXXXX...', '..XXXXXXXXXXX..', '.XXXXXXXXXXXXX.', '.XXX..XXX..XXX.',
    '.XXX..XXX..XXX.', '.XXXXXXXXXXXXX.', '.XXIXXXXXXXIXX.', '.XXXXXXXXXXXXX.', '.XXXXXXXXXXXXX.',
    '.XXXXXXXXXXXXX.', '.XX.XXX.XXX.XX.', '.X...X...X...X.'],
    t: ['  .---.  ', ' / {e} {e} \\ ', ' |  {m}  | ', ' |     | ', " '^'^'^' "], u: ['  ╭───╮  ', ' ╱ {e} {e} ╲ ', ' │  {m}  │ ', ' │     │ ', ' ╰╯╰╯╰╯╯ '] },
  robot: { e: [3, 10, 4], m: [7.5, 6.5], c: ['#b8c2d6', '#2b3245', '#ff6b6b'], a: { t: [7, 2] }, g: [
    '.......I.......', '.......X.......', '.XXXXXXXXXXXXX.', '.XSSSSSSSSSSSX.', 'XXS..SSSSS..SXX',
    'XXS..SSSSS..SXX', '.XSSSSSSSSSSSX.', '.XSSSSSSSSSSSX.', '.XXXXXXXXXXXXX.', '....XXXXXXX....',
    '..XXXXXXXXXXX..'],
    t: ['    o    ', '  __|__  ', ' [ {e} {e} ] ', ' [  {m}  ] ', '  ¯¯¯¯¯  '], u: ['    ◉    ', '  ╭─┴─╮  ', ' ┃ {e} {e} ┃ ', ' ┃  {m}  ┃ ', '  ╰───╯  '] },
  chick: { keep: 1, e: [4, 9, 4], m: null, c: ['#ffd84d', '#f2b33d', '#ff9fb4', '#2b2a33', '#ff9a3d', '#ff9a3d'], g: [
    '......XX.......', '.......X.......', '....XXXXXXX....', '..XXXXXXXXXXX..', '.XXX..XXX..XXX.',
    '.XXX..XXX..XXX.', 'XXIXXXBBBXXXIXX', 'XXXXXXXBXXXXXXX', 'XXXXXXXXXXXXXXX', '.XXXXXXXXXXXXX.',
    '..XXXXXXXXXXX..', '....XXXXXXX....', '.....F...F.....'],
    t: ['   ,   ', ' ( {e}>{e} ) ', '(  ___  )', '  " "  '], u: ['   ⌒   ', ' ( {e}▸{e} ) ', '(       )', '  ╯ ╰  '] },
  owl: { e: [2, 11, 4], m: null, c: ['#b07a4f', '#7a5133', '#f6e5c8', '#2b2a33', '#ff9a3d', '#ffb347'], g: [
    'SS...........SS', 'SSX.........XSS', 'XXXXXXXXXXXXXXX', 'XIIIIXXXXXIIIIX', 'XI..IXXXXXI..IX',
    'XI..IXXBXXI..IX', 'XIIIIXXBXXIIIIX', 'XXXXXXXXXXXXXXX', 'XXIIIIIIIIIIIXX', '.XIIdIIIIIdIIX.',
    '..XIIIIIIIIIX..', '...XXXXXXXXX...', '....F.....F....'],
    t: [' ,___, ', '({e},{e})', '{"""}', '-"-"-'], u: [' ▲___▲ ', '({e}▾{e})', '{vvv}', ' m m '] },
  bunny: { e: [4, 9, 7], m: [7.5, 11], c: ['#ece8f6', '#cfc8e4', '#ffaec4', '#ff8fb1'], g: [
    '...XX.....XX...', '...XI.....IX...', '...XI.....IX...', '...XI.....IX...', '...XXX...XXX...',
    '..XXXXXXXXXXX..', '.XXXXXXXXXXXXX.', '.XXX..XXX..XXX.', '.XXX..XXX..XXX.', '.XIXXXXNXXXXIX.',
    '.XXXXXXXXXXXXX.', '..XXXXXXXXXXX..', '....XXXXXXX....'],
    t: [' (\\_/) ', ' ( {e}.{e}) ', ' ( {m} ) ', ' (")(") '], u: [' ⎛⎞ ⎛⎞ ', ' ( {e}·{e} ) ', ' ( {m} ) ', ' ◖")("◗ '] },
  cow: { e: [3, 10, 4], m: [7.5, 10.5], c: ['#eeeae2', '#4a4048', '#ffb3c1', '#c46a7c', '#e8d5b0'], g: [
    'F.............F', 'FF...........FF', '.FXXXXXXXXXXXF.', 'SSXXSSXXXXXXXSS', 'SSX..SXXXX..XSS',
    '.XX..XXXXX..XX.', '.XXXXXXXXXXXXX.', '.XXIIIIIIIIIXX.', '.IIIIIIIIIIIII.', '.IIIINIIINIIII.',
    '.IIIIIIIIIIIII.', '..IIIIIIIIIII..'],
    t: ['\\(__)/ ', ' ({e} {e}) ', ' /   \\ ', '( o{m}o )'], u: ['╰(__)╯ ', ' ({e} {e}) ', ' ╱   ╲ ', '( ●{m}● )'] },
  pig: { keep: 1, e: [4, 9, 4], m: [7.5, 9.5], c: ['#ffb0c4', '#f28aa8', '#ff8fab', '#c4506e'], g: [
    'SS...........SS', 'SSS.........SSS', '.SSXXXXXXXXXSS.', '.XXXXXXXXXXXXX.', 'XXXX..XXX..XXXX',
    'XXXX..XXX..XXXX', 'XXXXIIIIIIIXXXX', 'XXXXINIIINIXXXX', 'XXXXIIIIIIIXXXX', '.XXXXXXXXXXXXX.',
    '..XXXXXXXXXXX..', '....XXXXXXX....'],
    t: ['^     ^', '( {e} {e} )', '( (oo) )', ' ( {m} ) '], u: ['◤     ◥', '( {e} {e} )', '( (••) )', ' ╰ {m} ╯ '] },
  octopus: { keep: 1, e: [4, 9, 4], m: [7.5, 7.5], c: ['#ff8a8a', '#e0606a', '#ffd0d0'], a: { n: [7, 8] }, g: [
    '....XXXXXXX....', '..XXXXXXXXXXX..', '.XXXXXXXXXXXXX.', '.XXXdXXXXXdXXX.', 'XXXX..XXX..XXXX',
    'XXXX..XXX..XXXX', 'XXIXXXXXXXXXIXX', '.XXXXXXXXXXXXX.', '..XXXXXXXXXXX..', '.XX.XX.X.XX.XX.',
    'XX..X..X..X..XX', 'X..XX..X..XX..X'],
    t: ['  .---.  ', ' ( {e} {e} ) ', '  ( {m} )  ', ' /(/|\\)\\ ', '~ ~ ~ ~ ~'], u: ['  ╭───╮  ', ' ( {e} {e} ) ', '  ( {m} )  ', ' ╱╱│││╲╲ ', '◡ ◡ ◡ ◡ ◡'] },
  bat: { keep: 1, e: [4, 9, 5], m: [7.5, 8.5], c: ['#7a6aa8', '#4d4170', '#ff9fc0'], g: [
    '..X.........X..', '..XX.......XX..', '..XIX.....XIX..', '..XXXXXXXXXXX..', 'S.XXXXXXXXXXX.S',
    'SSXX..XXX..XXSS', 'SSSX..XXX..XSSS', 'SSSXXXXXXXXXSSS', 'SSSSXXXXXXXSSSS', 'SS.SXXXXXXXS.SS',
    'S...SXXXXXS...S', '......XXX......'],
    t: ['/\\   /\\', '/\\( {e} {e} )/\\', ' \\/( {m} )\\/ ', '  "v"  '], u: ['◢◣   ◢◣', '╱╲( {e} {e} )╱╲', ' ╲╱( {m} )╲╱ ', '  ▾ ▾  '] },
  lizard: { keep: 1, e: [2, 11, 3], m: [7.5, 6.5, 5], c: ['#ffd166', '#a8642f', '#fff3d6', '#2b2a33', '#ffe29a'], a: { n: [7, 8] }, g: [
    '...XXXXXXXXX...', '..XXSXXXXXSXX..', '.XXXXXXSXXXXXX.', 'XX..XXXXXXX..XX', 'XX..XSXXXSX..XX',
    'XXXXXXXXXXXXXXX', 'XXXXXXXXXXXXXXX', '.XXXXXXXXXXXXX.', '..XSXXIIIXXSX..', 'FF.XXIIIIIXX.FF',
    'FFFXXIIIIIXXFFF', 'F..XSXXXXXSXX..', '....XX...XX.XXS', '............SX.'],
    t: [' __ __ ', '({e}  {e})', ' \\{m}/ ', '-<(::)>-', '  (::)~ ', '-<    >-'], u: [' ╭─╮╭─╮ ', '({e}  {e})', ' ╲{m}╱ ', '─<(▚▞)>─', '  (▚▞)∽ ', '─<    >─'] },
  snake: { keep: 1, e: [2, 7, 2], m: [5.5, 5.5], c: ['#5cc8b0', '#2f8f7a', '#ff5d7a'], a: { t: [5, 0], n: [9, 8], s: [3, 0] }, g: [
    '..XXXXXXX......', '.XXXXXXXXX.....', '.X..XXX..X.....', '.X..XXX..X.....', '.XXXXXXXXXX....',
    '..XXXXXXXXXX...', '...I...XXSXX...', '..I.I..XXSXX...', '......XXSXX....', '..XXXXXSXXX....',
    '.XXSXXSXXX.....', 'XXSX...........', 'XXSXXSXXSXXSXX.', '.XXSXXSXXSXXSXX', '.............XX'],
    t: ['  _____  ', ' / {e} {e} \\ ', ' \\_ {m} _/ ', '   ) (   ', ' (~~~~~) ', '(_______)'], u: ['  ╭───╮  ', ' ╱ {e} {e} ╲ ', ' ╲_ {m} _╱ ', '   ) (   ', ' (∿∿∿∿∿) ', '╰───────╯'] },
  koala: { e: [3, 10, 5], m: [7.5, 10], c: ['#a9aec0', '#8d93a8', '#f4eef2', '#3a3540'], g: [
    'SSS.........SSS', 'SIIS.......SIIS', 'SIIXXXXXXXXXIIS', 'SSXXXXXXXXXXXSS', '.XXXXXXXXXXXXX.',
    '.XX..XXXXX..XX.', '.XX..XNNNX..XX.', '.XXXXXNNNXXXXX.', '..XXXXXNXXXXX..', '...XXXXXXXXX...',
    '.....XXXXX.....'],
    t: ['@@     @@', '@( {e} {e} )@', ' (  #  ) ', '  ( {m} )  '], u: ['◖◗     ◖◗', '◖( {e} {e} )◗', ' (  ▼  ) ', '  ╰ {m} ╯  '] },
  raccoon: { e: [3, 10, 5], m: [7.5, 11], c: ['#9aa0ae', '#34313c', '#f2f2f4', '#2b2a33'], g: [
    'X.............X', 'XX...........XX', 'XIX.........XIX', 'XXXXXXXXXXXXXXX', 'XIIIXXXXXXXIIIX',
    'SSS..SSSSS..SSS', 'XSS..SSXSS..SSX', 'XXSSSXXXXXSSSXX', 'XXXIIIIIIIIIXXX', '.XXIIIINIIIIXX.',
    '..XXIIIIIIIXX..', '....XXXXXXX....'],
    t: ['/\\     /\\', '(#{e}###{e}#)', ' \\  .  / ', '  \\{m}/  '], u: ['◢◣     ◢◣', '(▓{e}▓▓▓{e}▓)', ' ╲  •  ╱ ', '  ╲{m}╱  '] },
  tiger: { keep: 1, e: [3, 10, 4], m: [7.5, 9], c: ['#ff9f43', '#3b2a20', '#fff3e3'], g: [
    '.XX.........XX.', 'XIXX.......XXIX', 'XXXXXXSXSXXXXXX', 'SXXXXXXSXXXXXXS', 'XXX..XXXXX..XXX',
    'SXX..XXXXX..XXS', 'XXXXXXXXXXXXXXX', 'SXXXIIINIIIXXXS', 'XXXIIIIIIIIIXXX', '.XXXIIIIIIIXXX.',
    '..XXXXXXXXXXX..', '....XXXXXXX....'],
    t: [' ()_()_() ', '=( {e} {e} )=', ' ( >{m}< ) ', '  ¦///¦  '], u: [' ◖◗═══◖◗ ', '≡( {e} {e} )≡', ' ( ›{m}‹ ) ', '  ¦╱╱╱¦  '] },
  lion: { keep: 1, e: [3, 10, 4], m: [7.5, 9.5], c: ['#ffc864', '#d9822b', '#fff1d6', '#8a4b2a'], g: [
    '....SSSSSSS....', '..SSSSSSSSSSS..', '.SSSXXXXXXXSSS.', 'SSSXXXXXXXXXSSS', 'SSX..XXXXX..XSS',
    'SSX..XXXXX..XSS', 'SSXXXXXXXXXXXSS', 'SSXXXINNNIXXXSS', 'SSSXXIIIIIXXSSS', '.SSSXXXXXXXSSS.',
    '..SSSSSSSSSSS..', '....SSSSSSS....'],
    t: ['¦,/\\/\\/\\,¦', '¦{¦( {e} {e} )¦}¦', '¦{¦( >{m}< )¦}¦', " ¦'\\/\\/\\/'¦ "], u: ['¦✺✺✺✺✺✺✺¦', '¦✺¦( {e} {e} )¦✺¦', '¦✺¦( ›{m}‹ )¦✺¦', ' ¦✺✺✺✺✺✺✺¦ '] },
  monkey: { keep: 1, e: [4, 9, 4], m: [7.5, 9], c: ['#a8744a', '#8c5b36', '#f6d3ad'], g: [
    '....XXXXXXX....', '..XXXXXXXXXXX..', '..XXXXXXXXXXX..', '.XXXIIIXIIIXXX.', 'SSXI..III..IXSS',
    'SIXI..III..IXIS', 'SSXIIIIIIIIIXSS', '..XIIIINIIIIX..', '..XXIIIIIIIXX..', '...XXIIIIIXX...',
    '....XXXXXXX....'],
    t: ['  .-"-.  ', 'C( {e} {e} )D', '  ( {m} )  ', "   '-'   "], u: ['  ╭───╮  ', '◖( {e} {e} )◗', '  ( {m} )  ', '   ╰─╯   '] },
  sheep: { e: [4, 9, 5], m: [7.5, 10], c: ['#efedf5', '#f3d3c3', '#e8b7a8', '#7a4f45'], g: [
    '...XX.XXX.XX...', '..XXXXXXXXXXX..', '.XXXXXXXXXXXXX.', '.XXXSSSSSSSXXX.', 'IIXSSSSSSSSSXII',
    'IIXS..SSS..SXII', '.XXS..SSS..SXX.', '.XXSSSSSSSSSXX.', '..XSSSSNSSSSX..', '..XXSSSSSSSXX..',
    '...XXSSSSSXX...', '....XXXXXXX....'],
    t: [' @@@@@@@ ', '@@ {e} {e} @@', ' @( {m} )@ ', '  @@@@@  '], u: [' ☁☁☁☁☁☁ ', '☁☁ {e} {e} ☁☁', ' ☁( {m} )☁ ', '  ☁☁☁☁  '] },
  duck: { e: [4, 9, 4], m: null, c: ['#eef0f5', '#c5cad8', '#ffb3c1', '#2b2a33', '#ff9a3d', '#ff9a3d'], g: [
    '......XX.......', '....XXXXXXX....', '...XXXXXXXXX...', '..XXXXXXXXXXX..', '..XX..XXX..XX..',
    '..XX..XXX..XX..', '..XIXXXXXXXIX..', '..XXBBBBBBBXX..', '...XXBBBBBXX...', '...XXXXXXXXX...',
    '..XXXXXXXXXXX..', '...FF.....FF...'],
    t: ['   _   ', ' ( {e} {e}) ', ' (=====) ', ' (     ) ', '  ^   ^  '], u: ['   ⌒   ', ' ( {e} {e}) ', ' (▬▬▬▬▬) ', ' (     ) ', '  ╯   ╰  '] },
  whale: { keep: 1, e: [2, 8, 6], m: [5.5, 8.5], c: ['#5aa9e6', '#3f86c4', '#dff3ff'], a: { t: [5, 3], n: [5, 11] }, g: [
    '...I...I.......', '....I.I........', '.....I.........', '..XXXXXXXX.....', '.XXXXXXXXXX..SS',
    'XXXXXXXXXXXX.SS', 'XX..XXXX..XXXS.', 'XX..XXXX..XXXX.', 'XXXXXXXXXXXXXX.', 'XIIIIIIIIIIIX..',
    '.XIIIIIIIIIX...', '..XXXXXXXXX....'],
    t: ['   . .   ', '   \\|/   ', ' .-"""-. ', '( {e} {e} )~<', ' (  {m}  )  ', "  '---'   "], u: ['   ◦ ◦   ', '   ╲│╱   ', ' ╭─────╮ ', '( {e} {e} )⋖', ' (  {m}  )  ', '  ╰───╯   '] },
  turtle: { keep: 1, e: [4, 9, 2], m: [7.5, 4.5], c: ['#8fd36a', '#c9894a', '#e8b46a'], a: { n: [7, 5] }, g: [
    '....XXXXXXX....', '...XXXXXXXXX...', '...X..XXX..X...', '...X..XXX..X...', '...XXXXXXXXX...',
    '....XXXXXXX....', '..SSSSSSSSSSS..', '.SSSISSSSSISSS.', 'XSSIIISSSIIISSX', 'XSSSISSSSSISSSX',
    '.SSSSSSSSSSSSS.', '.XX.........XX.'],
    t: ['  ___  ', ' ({e} {e}) ', '  ({m})  ', ' /#^#\\ ', '/#####\\', ' "   " '], u: ['  ╭─╮  ', ' ({e} {e}) ', '  ({m})  ', ' ╱⬡⬡⬡╲ ', '╱⬡⬡⬡⬡⬡╲', ' ◣   ◢ '] },
  dino: { keep: 1, e: [4, 9, 4], m: [7.5, 7.5, 3], c: ['#7fcf9a', '#4fae73', '#e9f7c8'], a: { t: [7, 2] }, g: [
    '.....S.S.S.....', '....SSSSSSS....', '...XXXXXXXXX...', '..XXXXXXXXXXX..', '..XX..XXX..XX..',
    '..XX..XXX..XX..', '..XXXXXXXXXXX..', '..XXXXXXXXXXX..', '...XXXXXXXXX...', '.FXXIIIIIIIXXF.',
    '...XIIIIIIIX.SS', '...XXIIIIIXXSS.', '...FFF...FFF...'],
    t: ['  /\\/\\/\\  ', ' ( {e} {e} ) ', ' ( {m}{m}{m} ) ', '<(     )> ', '  d   b  '], u: ['  ◢◣◢◣◢◣  ', ' ( {e} {e} ) ', ' ( {m}{m}{m} ) ', '◂(     )▸ ', '  ◣   ◢  '] },
  axolotl: { keep: 1, e: [4, 9, 4], m: [7.5, 7.5, 3], c: ['#ffb3c7', '#ff6f9a', '#ff8fb1'], g: [
    'SS...........SS', '..S.XXXXXXX.S..', 'SS.XXXXXXXXX.SS', '..SXXXXXXXXXS..', 'SSXX..XXX..XXSS',
    '..XX..XXX..XXS.', '..XIXXXXXXXIX..', '..XXXXXXXXXXX..', '...XXXXXXXXX...', '..XXXXXXXXXXX..',
    '.FXXXXXXXXXXXF.', '...XX.....XX...'],
    t: ['\\\\  ___  //', '=( {e} {e} )=', '//( {m}{m} )\\\\', '  (     )  ', '   "   "   '], u: ['⋛  ╭─╮  ⋚', '≡( {e} {e} )≡', '⋚( {m}{m} )⋛', '  (     )  ', '   ◣   ◢   '] },
};

export const ACCESSORIES = [
  ['none', 'None'], ['beanie', 'Beanie'], ['cap', 'Propeller cap'], ['crown', 'Crown'], ['bow', 'Bow'],
  ['headphones', 'Headphones'], ['glasses', 'Glasses'], ['shades', 'Shades'], ['scarf', 'Scarf'],
  ['flower', 'Flower'], ['party', 'Party hat'],
];

// Overlay grids: anchor, rows (bottom row lands on the anchor row + dy,
// centred on the anchor column), text glyph [typeset, unicode].
// Codes: 1 accent, 2 accent dark, 3 white, 4 gold, 5 red, 6 pink, 7 ink.
export const OVERLAYS = {
  beanie: { at: 't', dy: 0, g: ['....3....', '..11111..', '.1111111.', '212121212'], x: ['(_)', '◠'] },
  cap: { at: 't', dy: 0, g: ['...4.....', '.11111...', '1112111..', '222222222'], x: ['_n_', '▂◓▂'] },
  crown: { at: 't', dy: -1, g: ['4..4..4', '44.4.44', '4444444', '4454544'], x: ['\\^/', '♛'] },
  party: { at: 't', dy: 0, g: ['..3..', '..1..', '.161.', '.616.', '16161', '61616'], x: ['/\\', '▲'] },
  bow: { at: 'n', dy: 1, g: ['11.11', '11211', '11.11'], x: ['><', '⋈'] },
  flower: { at: 's', dy: 0, g: ['.6.6.', '66466', '.6.6.'], x: ['@', '✿'] },
};

export const PALETTES = [
  ['natural', 'Natural', null],
  ['ink', 'Ink', ['currentColor', '#8a8fa0', '#ff9fc0', '#7ee6ff']],
  ['mint', 'Mint', ['#7fdc8c', '#4fb36a', '#e8fff0', '#7ee6ff']],
  ['peach', 'Peach', ['#ffb38a', '#e9865a', '#fff0e6', '#ff6fa8']],
  ['berry', 'Berry', ['#ff8fb1', '#e0608a', '#ffe066', '#b48cff']],
  ['sky', 'Sky', ['#7ec8ff', '#4d9be6', '#eaf6ff', '#ffd84d']],
  ['lemon', 'Lemon', ['#ffd84d', '#e9a92e', '#fff6cc', '#ff8fb1']],
  ['lilac', 'Lilac', ['#b48cff', '#8a63e6', '#f0e8ff', '#7ee6ff']],
  ['cocoa', 'Cocoa', ['#b07a4f', '#7a5133', '#f3dcb8', '#ffc94d']],
  ['slate', 'Slate', ['#8a93a8', '#5c6378', '#e4e7ef', '#6fe3b0']],
  ['snow', 'Snow', ['#eef0f6', '#c5cad8', '#ffd6e2', '#7ee6ff']],
  ['custom', 'Custom', null],
];

export const FAVORITES = {
  animals: ['cat', 'fox', 'bunny', 'frog', 'penguin', 'ghost', 'robot', 'axolotl'],
  styles: ['story'],
};

export const NAMES = [
  'Pip', 'Mochi', 'Bean', 'Pebble', 'Biscuit', 'Noodle', 'Waffle', 'Juniper', 'Tofu', 'Maple',
  'Dumpling', 'Pickle', 'Clover', 'Button', 'Sprout', 'Nugget', 'Olive', 'Peanut', 'Ziggy', 'Bubbles',
  'Cocoa', 'Fig', 'Hazel', 'Luna', 'Miso', 'Nori', 'Poppy', 'Quill', 'Rolo', 'Sushi',
  'Taffy', 'Udon', 'Wren', 'Yuzu', 'Kiwi', 'Basil', 'Pudding', 'Marble', 'Comet', 'Toast',
];
