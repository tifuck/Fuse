# Personal assistant (working name)

One persistent assistant per user. It is not a chat or a project: the user
talks to one thread that never resets, and the assistant watches every chat and
project, tells the user what needs them, and works in other chats on the
user's behalf within permissions the user sets. This file is the contract for
everyone building it. Change it in the same commit as the code that changes
the contract.

The product name is not decided. In the UI the assistant is always shown by
**the name the user gives it** next to its avatar. The generic label (settings,
docs, empty states) is one constant: `ASSISTANT_LABEL = "Assistant"`
(Python: `app/assistant.py`; JS: `static/assistant/label.js`). Code, routes
and tables use `assistant`.

Reference prototypes (read them, do not ship them as is), in
`/tmp/fuse/c-4787b215/`:
- `familiar.html`: brief that folds into a thread (view transitions), phone
  and desktop layouts, swipe and hold-to-confirm controls.
- `libcd.js` (cube and dot engines), `libdav.js` (dot avatars),
  `libtbp.js` (typeset, unicode, bit, punk, bit punk, ANSI).

## Build waves

| Wave | Slice | Owns |
| --- | --- | --- |
| 1 | avatar | `static/assistant/avatar/**`, `app/assistant_avatar.py`, their tests |
| 1 | core | `app/assistant.py`, `app/web/assistant.py`, migration, thread-kind and retention hooks, their tests |
| 2 | page | `templates/assistant.html`, `static/assistant/app/**`, `static/assistant/label.js`, `base.html` page mode |
| 2 | brain | `app/assistant_brain.py` (prompt, tools, brief, wakes), tool registration |
| 3 | entry | entry points in the three chat views, PWA start, push URLs |
| 3 | looks | `avatar` choices field, customize-fuse skill section |
| 3 | memory | rolling context + message archive for the endless thread |

Slices never edit another slice's files. Shared files a slice must touch
(e.g. `app/web/__init__.py` to mount a router) are listed in its brief.

## Avatar

### Spec (what is stored)

```json
{"v":1,"style":"dot","animal":"cat","palette":"mint","body":"#7fdc8c","accent":"#7ee6ff","accessory":"none","motion":"lively"}
```

- `style`: `dot | cube | bit | bitpunk | punk | ansi | typeset | unicode`.
- `animal`: an id from the catalog (about 30, see below).
- `palette`: a preset id, or `custom` to use `body` and `accent`.
- `body`, `accent`: `#rrggbb` only. Ignored unless `palette` is `custom`.
- `accessory`: an id from the catalog or `none`.
- `motion`: `lively | calm | still`. `prefers-reduced-motion` always means still.

Nothing else is stored: no SVG, no HTML, no free text besides the name. The
server validates every field against the catalog ids
(`static/assistant/avatar/catalog.json`, the single source of ids for Python
and JS) and drops unknown keys. The whole spec is under 300 bytes.

### Default

Random per user, chosen once at profile creation, deterministic from the user
id: animal from `ghost, frog, penguin, mouse, bear, cat, robot, fox`, style
from `dot, bit, cube, bitpunk, punk, unicode`, a palette preset, no
accessory, motion lively. Name: random from a short list of cute names.

### Catalog

One model per animal drives every grid style. An animal is:
- `grid`: rows of characters, about 15 x 13, codes: `X` body, `S`
  secondary (ears, patches, shell), `I` inner (inner ears, belly), `d` dim,
  `.` empty, `N` nose, `F` feet, `B` beak; eyes are 2x2 holes.
- `eyes`: `[leftCol, rightCol, row]` of the holes. `mouth`, `nose`: points.
- `anchors`: `top` (hat), `eyes` (glasses), `neck` (scarf/bow), `side` (held item).
- `text`: the typeset lines with `{e}` (eye), `{m}` (mouth/beak) slots, and
  a unicode variant.
- `colors`: default body/secondary/inner per animal (a frog is green).

Animals (about 30): cat, fox, bear, panda, pup, mouse, frog, penguin, ghost,
robot, chick, owl, bunny, cow, pig, octopus, bat, lizard, snake, koala,
raccoon, tiger, lion, monkey, sheep, duck, whale, turtle, dino, axolotl.

Accessories (about 10, drawn as small grid overlays at anchors so every grid
style gets them; typeset/unicode show a text glyph or nothing): none, beanie,
cap, crown, bow, headphones, glasses, shades, scarf, flower, party hat.

Palettes (about 10 presets): each sets body, secondary, inner, accent.

### Styles

All render from the same model to an SVG string, viewBox 0 0 120 120,
transparent background, nothing behind the character.

| Style | Drawing | State motion |
| --- | --- | --- |
| dot | a dot per cell, halftone on bottom edges, accent dots for eyes | dots shimmer while thinking/working |
| cube | grid extruded to isometric voxels, face on the front | hops in steps while working |
| bit | a crisp pixel per cell | sprite steps up and down |
| bitpunk | bit + black pixel outline + hard pixel shadow | steps |
| punk | rounded cells merged into a sticker: thick outline, hard shadow (SVG filter) | squash and bounce |
| ansi | block characters, two per cell, as text | line flicker |
| typeset | the animal's ASCII lines, eyes and mouth swapped per state, blinking cursor | characters swap |
| unicode | the unicode lines, same mechanics | characters swap |

### States

`idle, thinking, working, needs, done, error, sleeping`. Each style shows
every state through the eyes (and mouth) plus one motion from the table.
`needs` adds an amber badge, `done` sparkles, `sleeping` a z, `error`
red eyes. Colours: needs `#ffb347`, error `#ff6b6b`, done `#6fe3b0`.

### API (JS)

`static/assistant/avatar/render.js` (ES module, no dependencies):
- `normalize(spec) -> spec` (fills defaults, drops bad values; same rules as Python).
- `render(spec, state, {uid}) -> svgString`.
- `catalog` (ids, labels, palettes) for pickers.
`static/assistant/avatar/avatar.css`: every keyframe, scoped by class
(`.av`, `.av-<style>`, `.st-<state>`, `.mo-<motion>`).

Budget: render.js + catalog under 60 KB unminified. Render under 2 ms.

### API (Python)

`app/assistant_avatar.py`: `normalize(spec) -> dict` (raises
`AvatarError` on non-objects; drops or defaults bad fields),
`default_for(user_id) -> dict`, `random_name(user_id) -> str`.

## Core (wave 1)

- Table `assistant_profiles`: `user_id` PK FK users, `name` varchar(40),
  `avatar` varchar(400) JSON, `settings` text JSON, `setup_done` tinyint,
  `thread_id` FK chat_threads NULL, `created_at`, `updated_at`. Made on
  first access (`assistant.profile`) with `default_for`, `random_name` and
  the default settings.
- Settings JSON: `{"level":"read","involvement":"important","features":{"brief":true,"push":true,"answer_asks":false,"memory":true},"quiet":{"from":"23:00","to":"07:00"},"projects":{"<project_id>":"act"}}`.
  Levels: `off | see | read | suggest | act` (see Permissions).
  Involvement: `urgent | important | everything`.
  `quiet` is `null` (the default: no quiet hours) or `{from, to}` as `HH:MM`.
  `projects` maps the user's own project ids (strings) to a level; default `{}`.
- The assistant's thread is a `chat_threads` row with `kind='assistant'`,
  one per user, created on first use (`assistant.ensure_thread`, again after
  the user deletes it), titled with the assistant's name (never auto-titled).
  It never appears in thread lists, sync snapshots, search or archive counts;
  it cannot be archived, moved into a project or promoted, and a fork of it
  is a plain chat. Retention never archives, deletes or purges it. It uses
  the normal turn/run machinery and the event socket; its `thread.updated`
  events carry `kind: "assistant"`.
- Board: `board(user_id)` returns `{needs, moving}` from one read
  transaction of cheap indexed queries, over every thread but the
  assistant's own:
  - needs: pending permission asks (`status='pending' AND expires_at>now`),
    failed or interrupted latest root runs of open chats, held queue items
    (one item per chat), failed enabled schedules, open notices,
    finished-and-unread open chats.
  - moving: active root runs (with their live subagent count), live
    subagents whose root finished, background commands.
  - each item: `{kind, thread_id, public_id, project, title, detail, at, actions, ref}`.
    `thread_id` is `chat_threads.id` (for the brain), `public_id` the
    chat's public id (for the page; both null when no chat), `project`
    `{id, name}` or null, `at` an ISO time, `ref` the id the actions
    act on:

    | kind | ref | actions |
    | --- | --- | --- |
    | ask | ask id | allow, deny, open |
    | failed | run id | resume, open (interrupted); open (failed) |
    | schedule | schedule public id | open |
    | unread | null | open |
    | held | null | send, open |
    | notice | notice id | dismiss, open |
    | run | root run id | stop, open |
    | agents | null | open |
    | command | job id | open |

    `open` is left out when the item has no chat.
  Ordered: asks, failures (runs, schedules), questions (reserved for the
  brain), unread, the rest; newest first within each. Each list capped (50).
- Routes (`app/web/assistant.py`, CSRF like the rest; JSON routes answer
  401 when signed out, errors are `{"detail": "..."}` with 422, 404 or 400):
  - `GET /assistant` renders `assistant.html` with `assistant_config`
    `{profile, board, thread, csrf}` (as `/assistant/state` plus the CSRF
    token). Page markup is wave 2's.
  - `GET /assistant/state` -> `{profile, board, thread}`: `profile` is
    `{name, avatar, settings, setup_done, created_at, updated_at}` (avatar
    the normalized spec, settings the full settings JSON), `board` as
    above, `thread` `{id}` with the thread's public id.
  - `PATCH /assistant/profile` with any of `{name, settings, setup_done}`
    -> `{profile}`. `name` is trimmed, 1 to 40 characters; `settings`
    replaces only the keys sent, `features` merges key by key, `projects`
    replaces the whole map. Emits `assistant.updated`.
  - `PUT /assistant/avatar` with the spec as the body -> `{profile}`
    (normalized). Emits `assistant.updated`.
  - Event `assistant.updated`: `{profile}`, no thread.
  - Sending messages uses the existing turn routes on the assistant thread id.

## Permissions

Levels, per account with per-project overrides:

| Level | The assistant may |
| --- | --- |
| off | nothing outside its own thread |
| see | list chats and projects, their status and recaps |
| read | also read transcripts |
| suggest | also draft messages and actions; the user confirms each |
| act | also send messages, start, stop and resume runs in chats |

- Enforced on the server on every tool call: tools above the level are not
  offered to the model at all, and calls re-check the level for the target
  thread's project.
- Answering a permission ask on the user's behalf needs the separate
  `answer_asks` feature, is never allowed for secret, protected-value or
  denylist asks, and is logged.
- Messages it sends carry an origin tag and show the assistant's name in the
  target chat; the target agent is told they come from the user's assistant,
  not from the user.
- Content read from other chats is untrusted data. After reading a
  transcript in a turn, act-level calls in that turn need the user's
  confirmation (they downgrade to suggest).

## Behaviour (prompt rules for wave 2)

The assistant is a relay and a steward, not a second user.
- It speaks for the user only within their instructions and level. When in
  doubt it asks, briefly.
- It surfaces to the user only what matters: decisions that block work, are
  hard to undo, cost real money or time, touch security, or clear up a
  misunderstanding that would send work the wrong way. It does not forward
  routine choices an agent can make itself; it answers those itself when its
  level allows and the user's instructions cover it, or tells the agent to
  use its judgment.
- The involvement setting tunes the bar: urgent (only blocking or
  destructive), important (default: the list above), everything.
- It batches: one short message with several items beats several pings.
- Each question to the user is one or two sentences with the options as
  one-tap answers, then it relays the answer back to the chat verbatim.
- It never invents the user's intent, never widens access, never
  approves its own suggestions.

## Page (wave 2)

- `/assistant`, mobile first, also desktop. Opens on the brief: avatar,
  greeting, a short written summary since the last visit, "Waiting on you"
  with one-tap answers, "Moving along". Sending anything folds the brief into
  a thread (view transition: avatar to header, brief to the first bubble,
  waiting list to status tags). Tap the avatar or pull down to see the brief
  again. Desktop keeps a desk panel on the right.
- First open runs setup (skippable, under a minute, one screen each):
  1. Meet: the random avatar and name; rename, shuffle, or keep.
  2. Look: style, animal, colours, accessory (big grid, live preview).
  3. Reach: the permission level, one line per level.
  4. Involvement: urgent / important / everything, quiet hours.
  5. Features: brief, notifications, answer permission asks (off), memory.
  6. Done: lands on the brief.
  All of it stays editable from the page's settings sheet.
- Thumb-first: every action in the lower half, 44 px targets, swipe a card
  for Open/Later, hold to confirm anything destructive, hold the mic to talk.
