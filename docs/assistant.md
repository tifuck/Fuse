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
| 2 | brain | `app/assistant_brain.py`, `app/assistant_tools.py`, `app/assistant_actions.py` (prompt, tools, actions, brief, board events), tool registration |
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

### Avatar choices

Any chat agent can offer new looks the way it offers project logos and
backdrops: `create_artifact` with `choices` `{"avatar": [{name, spec}, ...]}`,
1-4 options (the customize-fuse skill says when and how).

- **Checked on write** (`app/artifacts.py` `_avatar_spec`): an option is
  exactly `{name, spec}`; `name` is a 1-40 character label (not the
  assistant's name). `spec` keys are only `v` (1), `style`, `animal`,
  `palette`, `body`, `accent`, `accessory`, `motion`; every id must be
  in `catalog.json` and `body`/`accent` are `#rrggbb` with palette
  `custom` only. Anything else is refused with the allowed ids, not
  defaulted. The stored spec is `assistant_avatar.normalize`d.
- **Preview**: the choices page's CSP loads nothing from Fuse, so for a
  document with an `avatar` field `render_document` inlines `models.js`,
  `render.js` (each wrapped in a function, exports as a local object) and
  `avatar.css` as `window.FUSE_AVATAR`, built once per process. The kit
  (`app/artifact_choices.js`) draws each option idle with its motion and
  marks the one equal to the current look as in use.
- **Apply** (`static/chat/choices.js`, all three views): Use this needs a
  real click; the chat reloads the options from `GET /a/{id}/choices`,
  shows the current and the new avatar in Fuse's confirm, then sends the
  server's copy with `PUT /assistant/avatar`, which emits
  `assistant.updated`. The current look comes from `GET /assistant/state`,
  loaded once per chat page.

## Core (wave 1)

- Table `assistant_profiles`: `user_id` PK FK users, `name` varchar(40),
  `avatar` varchar(400) JSON, `settings` text JSON, `setup_done` tinyint,
  `thread_id` FK chat_threads NULL, `created_at`, `updated_at`. Made on
  first access (`assistant.profile`) with `default_for`, `random_name` and
  the default settings.
- Settings JSON: `{"level":"read","involvement":"important","features":{"brief":true,"push":true,"answer_asks":false,"memory":true},"quiet":{"from":"23:00","to":"07:00"},"projects":{"<project_id>":"act"},"open_on":"assistant","last_seen":null}`.
  Levels: `off | see | read | suggest | act` (see Permissions).
  Involvement: `urgent | important | everything`.
  `quiet` is `null` (the default: no quiet hours) or `{from, to}` as `HH:MM`.
  `projects` maps the user's own project ids (strings) to a level; default `{}`.
  `open_on` is `assistant` (the default) or `chat`: where `GET /start` lands.
  `last_seen` is the ISO time of the user's last visit, set only by
  `POST /assistant/seen` (a PATCH that sends it is refused).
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
    open questions (a chat's closing ask_user, newer than 14 days; that chat
    is not listed as unread too), finished-and-unread open chats.
  - moving: active root runs (with their live subagent count), live
    subagents whose root finished, background commands.
  - each item: `{kind, thread_id, public_id, project, title, detail, at, actions, ref, ack}`.
    `thread_id` is `chat_threads.id` (for the brain), `public_id` the
    chat's public id (for the page; both null when no chat), `project`
    `{id, name}` or null, `at` an ISO time, `ref` the id the actions
    act on:

    | kind | ref | actions |
    | --- | --- | --- |
    | ask | ask id | allow, deny, open |
    | failed | run id | resume, dismiss, open (interrupted); dismiss, open (failed) |
    | schedule | schedule public id | dismiss, open |
    | question | null | dismiss, open; `options` holds its answers |
    | unread | null | open |
    | held | null | send, open |
    | notice | notice id | dismiss, open |
    | run | root run id | stop, open |
    | agents | null | open |
    | command | job id | open |

    `open` is left out when the item has no chat. A failed item's `detail`
    is the run's error (secrets redacted), else "Failed" or "Interrupted".
  - Acknowledgement (table `attention_acks`): every needs item has an
    `ack`, `<kind>:<what it is about>` (`failed:<run id>`,
    `schedule:<public id>@<fire time>`, `question:<thread>@<asked at>`, …),
    so a new failure, fire or question is a new item. Later hides one item
    for 2 hours on every device; Dismiss hides a failure (run or schedule)
    for good. Opening a page or a chat never acknowledges anything; the
    user acts on the one item. A question's Dismiss deletes the question.
  Ordered: asks, failures (runs, schedules), questions (chats' closing
  questions, see Questions), unread, the rest; newest first within each. Each list capped (50).
- Routes (`app/web/assistant.py`, CSRF like the rest; JSON routes answer
  401 when signed out, errors are `{"detail": "..."}` with 422, 404 or 400):
  - `GET /assistant` renders `assistant.html` with `assistant_config`
    `{profile, board, thread, model, models, csrf}` (as
    `/assistant/state` plus the models the user can pick and the CSRF token). `models` is
    `[{type, title, models: [{id, name}]}]`, one group per provider, from the
    same source as `/chat`'s picker (`_models_page_families`).
    Page markup is wave 2's.
  - `POST /assistant/acks` `{ack, later?, undo?}` hides one board item
    (`later: true` for 2 hours; else a failure for good) or shows it again
    (`undo: true`); 422 for an ack that is no board item's or a permanent
    dismiss of anything but a failure. The board updates.
  - `POST /assistant/questions/{public_id}/dismiss` drops that chat's open
    question (404 when it has none) without a turn; the board updates.
  - `GET /start` (the web app manifest's `start_url`) redirects (303) a
    signed-in user to `/assistant`, or to `/chat` when `open_on` is `chat`;
    signed out, to `/login?next=/start`.
  - `GET /assistant/state` -> `{profile, board, thread, model}`: `profile` is
    `{name, avatar, settings, setup_done, created_at, updated_at}` (avatar
    the normalized spec, settings the full settings JSON), `board` as
    above, `thread` `{id}` with the thread's public id, `model` the model
    the assistant uses (`assistant_brain.default_model`: its thread's model,
    else the user's latest chat's; `""` when there is none).
  - `PATCH /assistant/profile` with any of `{name, settings, setup_done, model}`
    -> `{profile, model}` (`model` as in `/assistant/state`). `name` is
    trimmed, 1 to 40 characters; `settings` replaces only the keys sent,
    `features` merges key by key, `projects` replaces the whole map;
    `model` is trimmed, 1 to 200 characters, and is written to the
    assistant thread's `chat_threads.model` (the thread is made first if
    needed). Emits `assistant.updated`.
  - `PUT /assistant/avatar` with the spec as the body -> `{profile}`
    (normalized). Emits `assistant.updated`.
  - Event `assistant.updated`: `{profile}`, no thread.
  - Sending messages uses the existing turn routes on the assistant thread id.

## Entry points (wave 3)

- **Pinned row.** On `/chat`, every view draws a row above the sidebar's
  lists (before `[data-history-top]`: above the Chats/Projects bar in
  Console and Tail, above New chat in Desktop) with the avatar, the name and
  one status line (`2 need you, 1 failed, 1 question, 3 running`, else
  `N ready`, else `All clear`), linking to `/assistant`. "Need you" counts
  only what blocks work until the user acts (asks, held messages) and is
  amber; failures are their own red count; questions are neutral; unread
  chats and notices are not counted. The page's tags count the same way.
- **Header toggle.** At the end of the header (`[data-chat-bar]`) in every
  view: the avatar and the name, with one count in a small bubble on the
  avatar's corner (`entryView`'s `badge`: what waits in amber, else failures
  in red, else questions, else what runs in the accent; the full status is the toggle's label), edged amber
  while something needs the user; a phone (640 px and under) keeps the
  avatar and its bubble. The
  assistant page puts its way back ("Back to chat", "Chats" when the tab
  came from no chat) in the same spot with the same height and shape, so
  one place flips between the two pages.
- Both are the theme's markup (`assistantRowHtml(view)`,
  `assistantHeadHtml(view)` in `static/themes/<id>/sidebar.js`, styles in
  `styles/assistant-entry.css`); the runtime (`static/chat/assistant.js`,
  pure parts in `static/chat/assistant-core.js`) places them, reads
  `GET /assistant/state` once and follows `assistant.board` and
  `assistant.updated` on the chat socket. The avatar's state: needs,
  error while a failure is not dismissed, sleeping in quiet hours, working
  while chats run, else idle.
- **In the chat.** A failed turn's error line has Dismiss next to Continue,
  and a chat's closing question has "Dismiss question", in every view
  (`[data-attn-dismiss]`, hidden by default): `static/chat/assistant.js`
  shows each while the board lists that item for the open chat and clears
  it for good on a tap.
- **Keys.** Ctrl/Cmd+J opens `/assistant` from a chat. The chat page keeps
  where it was in sessionStorage (`fuse.assistant.from`); on `/assistant`,
  Ctrl/Cmd+J, Esc and the top bar's
  way back go there (else `/chat`).
- **Hidden thread.** The `/chat` sidebar drops `thread.updated` events of
  `kind: "assistant"` (the server keeps sending them: `/assistant` follows
  its own thread through them).
- **Front door.** The manifest's `start_url` is `/start` (see Routes); the
  page's settings sheet has an "Open Fuse on" choice. The service worker
  treats `/chat` and `/assistant` windows as the app's: a push whose `url`
  is `/assistant` is not shown while a focused window is on `/assistant`,
  and a click focuses a window already there (else navigates an app window,
  else opens one).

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
  confirmation (they downgrade to suggest). The run's request records the
  read, so a resumed leg stays tainted after a mid-turn compaction folded
  the call away.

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

## Cards (wave 2, shared with the page)

- **Question card.** Tool `ask_user` `{question (<= 200 chars), options (2-4 strings, <= 40 chars each), chat?}`
  (`chat`: a chat's public id). It returns at once with a short ack and stays
  a normal tool call in the assistant thread's transcript; its trace's
  `output` holds `{"question","options","chat"}` as JSON. The page draws the
  last unanswered `ask_user` as a card; a tap sends the option text as an
  ordinary user message to the assistant thread, and the assistant relays it.
- **Confirm card.** At level `suggest`, and for any action in a turn after
  `read_chat` (tainted), the action tools do nothing and answer with:

  ```json
  {"proposal": {"id": "ap_<32 hex>", "action": "send_to_chat", "summary": "Send to “Deploy fix”: “Use the staging DB.”",
                "args": {"chat": "<public id>", "text": "Use the staging DB.", "mode": "queue"}, "exp": 1765000000,
                "sig": "<64 hex>"}}
  ```

  `action` is `send_to_chat | start_chat | stop_run | resume_run | answer_ask`;
  `args` are the normalized arguments (`{chat, text, mode}`, `{text, project?}`,
  `{chat}`, `{chat}`, `{ask_id, decision}`). The same JSON is the tool's
  trace `output`. `sig` is HMAC-SHA256, keyed from `APP_SECRET`
  (`sha256("fuse.assistant-proposal.v1\0" + secret)`), over the
  `id`, the `action`, the canonical `args` JSON (sorted keys), the user
  id and `exp`, joined by newlines. `exp` (Unix seconds) is 7 days after the
  card is made, well inside the ledger's 30-day retention, so an id whose
  receipt was pruned can never run again; an expired card answers
  `{"ok": false, "error": "this proposal expired; ask again"}`.
- **`POST /assistant/actions`** (CSRF like other writes), body: the proposal
  object (or `{"proposal": {...}}`). The server verifies `sig` (400
  `{"ok": false, "error": "invalid proposal"}` on a forged, altered or
  foreign card), checks the level and the target again as the user, executes
  it once and answers 200 `{"ok": true, "result_text": "..."}` or
  `{"ok": false, "error": "..."}`. Executed ids are kept in the command ledger
  (`chat_commands`, `assistant-action:<id>`): a replay answers
  `{"ok": false, "error": "already done"}`; a failed execution frees the id.
- **Board events.** `assistant.board` `{board}` (as in `/assistant/state`)
  on the chat event stream after a permission ask is raised or settled, a
  root run starts or ends, a notice is posted or dismissed, or a chat is
  read; at most one per user per second, the last change always sent.
  Only users with an assistant profile get them.
- **Brief.** `GET /assistant/brief` -> `{"text": "..." | null, "fingerprint":
  "<16 hex>" | null, "generated_at": "<ISO>" | null, "pending": bool}`. When
  the board (or the recaps since `last_seen`) changed, it starts one short
  model call in the background and answers `pending: true` with the old
  text; `assistant.brief` `{text, fingerprint}` carries the new one; a board that changes while one is written gets its
  own call once that one lands. Chats are
  named as `[name](fuse:chat/<public_id>)`. `text` is null with the brief
  feature off or level `off`; an empty board is "Nothing needs you right
  now." without a model call. `POST /assistant/seen` -> `{"ok": true,
  "last_seen": "<ISO>"}`.
- **Origin line.** Every message the assistant sends into a chat (or starts
  one with) is a user message there whose first line is
  `From <name>, your assistant:`, added by the server.

## Brain (wave 2)

`app/assistant_brain.py` (reach, prompt, digest, brief, board events),
`app/assistant_tools.py` (the tool family), `app/assistant_actions.py`
(execution, proposals, `confirm`).

- A turn of the `kind='assistant'` thread (`chat_runtime`) is never a coding
  turn: no workspace, shell, subagent, skill or artifact tools. It gets the
  assistant's system prompt (identity with the profile name, the Behaviour
  rules, the involvement and the level, project overrides), web search as
  usual, memory when both the account and `features.memory` allow it, and
  the tools its level allows. The prompt changes only with those settings;
  the live board digest (counts and the top items) rides the per-turn
  session tail so the prompt cache holds.
- Tools by level (offered at the highest level among the account's and its
  project overrides; every call reads the settings again and checks the
  level for its own target's project):

  | Level | Tools |
  | --- | --- |
  | any | `ask_user`, `recall_conversation` (see Memory) |
  | see | `list_work` (the board), `find_chat` (title or project name) |
  | read | `read_chat` (chat, last_n <= 40): an untrusted-data envelope; taints the turn |
  | suggest | `send_to_chat` (queue or steer), `start_chat`, `stop_run`, `resume_run`: proposals |
  | act | the same, executed as the user |

  `answer_ask` (allow once or deny) needs `features.answer_asks`, never
  takes a secret-named, environment-secret, protected-value or denylist ask
  (`permissions.user_only`), and logs every answer. Items in projects whose
  level is below `see` are left out of the board, digest, search and brief.
- Execution uses the page's own paths: `chat_runs.queue_message` (queue),
  `chat_run_state.steer_turn` (steer; falls back to queue when nothing
  runs), `create_thread` + `start_turn` + `chat_runs.start` (start: the
  project's default model, else the assistant thread's, else the user's
  latest chat's), `chat_runs.cancel_wait` (stop), `chat_recovery.resume_run`
  (resume), `permissions.resolve` (answer).
- The brief is cached per process by fingerprint (lost on restart; the next
  GET regenerates) and written by one call on the assistant's default model.
- Unattended wakes of the assistant (proactive messages) are not built yet.

## Questions

A chat's next step, written by its agent (`app/chat_questions.py`).

- **Tool.** Every main chat (not subagents, not the assistant's thread, which
  has its own `ask_user`) is offered `ask_user` `{question (<=200),
  options (2-4, each <=5 words and 40 characters)}`, search on or off; it is a direct tool, not a
  `run_code` helper. Its description limits it to the last step of a turn
  with a real decision for the user, with a declining option.
- **It ends the turn.** Alone in its step and valid, it ends the run after
  the tool round: no further model round, whatever the model would write
  (`chat_runtime`; its trace gets `ends_turn`). A message the user sent
  meanwhile wins: the round goes on and there is no question. Sharing its
  step, it is refused (`not_alone`) and the turn goes on.
- **One per chat.** `chat_questions` keeps the chat's one open question for
  the board: `finish_run` of a completed root turn writes it (or clears it
  when the turn did not end on one), starting any turn and editing the
  transcript remove it, a dismiss deletes it, the thread's deletion cascades.
  The board shows it for open chats, newer than 14 days.
- **In the chat** (all three views): the latest reply's question is a card
  (`nextHtml(items, question)`) whose answers fill the composer, the first
  also its gray text (Tab); its tool row is not drawn. An earlier reply's
  question stays as one "Asked" line (`askedHtml`).
- **On the board**: a Waiting card with the chat and project, the question
  and its answers. An answer saves the chat's draft (`PUT /chat/drafts`) and
  opens the chat, where the user sends it; Open, Later and Dismiss as usual.
- **Suggested replies** (`chat_recaps`, opt-in) are the fallback next step:
  generated only for a turn that did not end on a question, shown only in
  the chat, never on the board.

## Page (wave 2)

- `/assistant`, mobile first, also desktop: a dashboard with no
  conversation. One layout in every view: a top bar (Chats, the name, a
  connection problem if any, Settings on the right) over the overview.
  - **Overview:** the brief (avatar, greeting, a short written summary since
    the last visit), an at-a-glance strip with one count per panel (Waiting,
    Failed, Running, Finished; a tap brings the panel into view), then the
    panels (`PANELS` in `state.js`): Waiting on you (asks, questions,
    proposals, held messages; one-tap answers), Failed, Running (runs,
    subagents, background commands; hold to stop), Finished, Notices.
    Waiting on you and Running always show, with an empty line; the others
    only when they hold something.
  - **Wide (960 px and up):** the panels in a grid, Waiting on you across
    the top.
  - The assistant's thread stays behind the page: its open question and
    proposals show as waiting cards, and a question's option is sent to the
    thread as the user's turn (with the assistant's model; none set opens
    Settings on its Model page).
- First open runs setup (skippable, under a minute, one screen each):
  1. Meet: the random avatar and name; rename, shuffle, or keep.
  2. Look: style, animal, colours, accessory (big grid, live preview).
  3. Reach: the permission level, one line per level.
  4. Involvement: urgent / important / everything, quiet hours.
  5. Features: brief, notifications, answer permission asks (off), memory.
  6. Done: lands on the brief.
  All of it stays editable from the page's settings sheet.
- Thumb-first: 44 px targets on touch, every card's actions as visible
  buttons (its own on the left; Open and Later on the right), hold to
  confirm anything destructive.
- Drawn in the user's chat view. `assistant.css` holds the layout and reads
  the view's font and palette; its size and shape tokens (`--a-r-*`,
  `--a-fs`, `--a-ctl`, `--a-bar-h`, `--a-panel-bg`, …) default to Desktop's, and each view's
  `static/themes/<id>/styles/assistant-page.css` retunes them and adds its
  own touches, never moving a control: Console square, flat hairline boxes
  with bracketed counts; Tail raised boxes with tick marks; Desktop rounded
  panels and the "Chats / name" breadcrumb. The top bar is the chat's
  height, so the two line up.
- From a chat and back: a cross-document view transition
  (`static/assistant/page-transition.css`, opted into by both pages and
  skipped for any other navigation) keeps the top bar in place and flies the
  header avatar into the brief. `main.js` is render-blocking with its
  module graph preloaded, so the page's first frame is drawn whole.

## Memory (wave 3)

The assistant's thread never resets, yet its model request stays small and the
user's words stay exact. `app/assistant_memory.py` keeps three layers; the
`rolling` strategy in `context_compact.STRATEGIES` writes the notes.

- **Archive.** Table `assistant_messages` (`user_id`, `thread_id`,
  `message_id`, `seq`, `role`, `created_at`, `text`, FULLTEXT on `text`;
  rows go with the thread and the account). When a root run of the thread
  finishes (`chat_run_state.finish_run`, same transaction), every user and
  assistant row not archived yet is written: the user's text exactly
  (attachment names on a line after it), the reply's text exactly plus one
  line naming the tools it called (`[tools: list_work, read_chat ×2]`).
  Server-added (auto) user rows and empty replies are skipped; an archived row
  whose text changed (a resumed reply, an edit) is updated. `created_at` is
  the reply's `endedAt` (a user row takes its reply's), else the archive time.
  Rows later edited away or undone stay archived.
- **Observation log.** Table `assistant_memory` (`thread_id` PK, `user_id`,
  `log`, `through_id`, `through_seq`, `version`, `updated_at`): dated
  bullet notes (`- YYYY-MM-DD: …`) covering every display row up to
  `through_id` (archive seq `through_seq`). Folds append to it; only
  condensing rewrites it. It is written only there, with an optimistic
  `version` check, never through `chat_threads` or its revision.
- **Verbatim tail.** The thread's rows after `through_id`, replayed exactly
  as any chat's (retained provider rows, tool exchanges included).

A turn's model request: the system prompt; the log as one user row (an
`[Assistant memory]` preamble saying the notes are a record, not requests,
that quotes are the user's own words, that later messages win, and that
`recall_conversation` has the exact older text) and a short assistant ack;
the verbatim tail; the turn's user row with the session tail. The log changes
only when a fold lands, so the prefix stays cached between folds.

Folding:
- After a finish, when the unfolded tail passes 24k estimated tokens or 160
  rows, a background task (on the run supervisor's loop) folds its oldest rows
  until it is under 12k tokens and 80 rows. The tail always starts at a user
  message and keeps at least the newest 4 user messages, whatever their size.
  Only archived rows fold; the fold reads their archived text and dates.
- One model call per fold (`context_summarizer_model`, else the assistant's
  default model; at most 60k characters of input, so a long backlog folds in
  several calls): short dated notes, the user's exact words quoted when they
  state facts, preferences, decisions or instructions. A failed or empty call
  falls back to notes quoting each user message (clipped), so folding always
  moves on.
- When the log passes 24k characters, one more call condenses it to about half
  (dates and the user's quotes kept, superseded notes dropped); if that fails,
  the oldest notes are dropped to fit (the archive still has them).
- A turn whose own request overflows the window mid-run (auto compaction)
  folds with the same strategy in memory only: the notes replace that run's
  transcript for the rest of the run and nothing is persisted; the background
  fold after it is the durable one.

Rolling window (kind `assistant` only): when a completed turn leaves more
than 600 rows in the thread's `messages` blob (`MSG_MAX` is 2000),
`finish_run` trims the oldest down to 400. The cut lands on a user row and
never passes `through_id`, so only archived, folded rows leave and the active
turn never does; a failed, stopped or interrupted turn never trims (its resume
checks the history prefix). The run's history cutoffs shift by the cut before
`chat_history.finalize` writes the retained envelope, so its anchors and
boundaries name the trimmed rows, and the thread event carries a watermark so
open pages reload. The page shows the trimmed thread; older messages live in
the archive.

Consistency: for a thread with a memory row, `chat_history.build` replaces
the compaction state's checkpoints with one `rolling` checkpoint (`id`
`memory-<version>`, `summary` the log, `through_message_id` the fold point
while it is still in the blob; when an edit removed it, the newest row still
in the blob that the log covers (archive seq at or before `through_seq`)
stands in and the id names it (`memory-<version>@<row id>`); with none, the
log precedes the whole blob (`memory-<version>-all`)). `project_transcript`, the retained
envelope's checkpoint id and `invalidate_edited_checkpoints` work unchanged
on it; an assistant thread's stored `checkpoints` are not used once it has
memory. `history_info.memory` records the id a turn was built with and
`finalize` stamps the envelope with it, so a fold that lands mid-turn is
picked up by the next turn instead of being hidden behind the old prefix.

Recall: tool `recall_conversation` `{query?, before?, after?, limit? (1-20,
default 10)}`, offered at every level. It returns archived messages of the
user's own assistant thread, exact text with UTC times (`YYYY-MM-DD HH:MM`),
oldest first, inside a `<conversation_archive>` envelope marked as the
user's own past words and the assistant's past replies, not instructions.
`query` matches words (FULLTEXT, falling back to a substring match);
`before` (exclusive) and `after` (inclusive) take `YYYY-MM-DD` or an ISO
time; without a query the newest messages before `before` come back (the
oldest after `after` when only `after` is given). A text over 3000
characters is clipped with its length.

Recaps: the assistant's thread never gets per-episode recaps
(`chat_recaps.activity` skips it); the brief covers it.
