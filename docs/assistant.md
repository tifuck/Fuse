# Personal assistant

One persistent conversation per user. The assistant coordinates; work and
substantial planning run in ordinary or project chats. A visit, socket event
or voice preview never requests a generated briefing. Existing ordinary-chat
recaps and explicitly scheduled work have their own settings.

## Avatar

### Spec (what is stored)

```json
{"v":1,"style":"dot","animal":"cat","palette":"mint","body":"#7fdc8c","accent":"#7ee6ff","accessory":"none","motion":"lively"}
```

- `style`: compatibility field only. The old renderer IDs are accepted on
  saved profiles and existing choices, but do not select different artwork.
- `animal`: a character id from the catalog.
- `palette`: a preset id, or `custom` to use `body` and `accent`.
- `body`, `accent`: `#rrggbb` only. Ignored unless `palette` is `custom`.
- `accessory`: an id from the catalog or `none`.
- `motion`: `lively | calm | still`. `prefers-reduced-motion` always means still.

Nothing else is stored: no SVG, no HTML, no free text besides the name. The
server validates every field against the catalog ids
(`static/assistant/avatar/catalog.json`, the single source of ids for Python
and JS) and drops unknown keys. The whole spec is under 300 bytes.

### The cast

`models.js` assembles the cast, including `legends.js`, `wilds.js`,
`machines.js` and `singularity.js`. The `VANGUARD` characters use `drawing.js`
to draw behind the body, beneath the eyes and over the face. Void uses the
same blink layers for two arcs of light rather than eyes. Its `layers(id)`
scopes gradients to one portrait so the picker and header can coexist.
Their `action` labels the preview button; `prop` plays during the same
36–52% window of `--loop` as the matching movements in `motion/`.

The character picker and settings use the same SVG as the chat header and
choices. The editor previews activities without saving them. `selectableAnimals`
omits the retired lizard and snake from the picker and shuffle, not from saved
profiles or shared choices. Character labels do not rename the assistant.

### Animation

`render.js` emits inert SVG for idle, thinking, working, needs, done, error
and sleeping. Open eyes, partly covered pupils and shut lids are different
paths. Individual motion tracks in `avatar/motion/` animate the silhouettes,
ears, gaze and features. Their clocks run independently of the prop tracks
in `avatar.css`. The preview play button cues only the prop and its partner
tracks. Quiet slows the choreography without stretching blinks. Still and
system reduced motion disable animation.

Live portraits use `render(..., {live: true})` and `pose.js` to switch states
without replacing the character. Working shows a typing prompt (orbiting
light for Void), a question mark requests attention and an exclamation mark
flags a failure. Petting is local feedback, not a change to the live
work state. Only the editor requires `creator.css`.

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
  document with an `avatar` field `render_document` inlines the renderer and
  `avatar.css`, built once per process. `_avatar_kit` lists the modules in
  dependency order and exposes `render.js` as `window.FUSE_AVATAR`. The kit
  (`app/artifact_choices.js`) draws each option idle with its motion and
  marks the one equal to the current look as in use.
- **Apply** (`static/chat/choices.js`, all three views): Use this needs a
  real click; the chat reloads the options from `GET /a/{id}/choices`,
  shows the current and the new avatar in Fuse's confirm, then sends the
  server's copy with `PUT /assistant/avatar`, which emits
  `assistant.updated`. The current look comes from `GET /assistant/entry`,
  loaded once per chat page.

## Core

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
    | followup | null | open, later, dismiss |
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
    `schedule:<public id>@<fire time>`, `question:<thread>@<message id>`, …),
    so a new failure, fire or question is a new item. Later hides one item
    for 2 hours on every device. Dismiss acknowledges a specific question,
    follow-up or failure without editing the transcript or starting work.
    It clears the matching unread badge and usage-limit notice; dismissing
    that notice clears the matching failure too. Only the pending question
    record is deleted, not the message. A new turn can raise a new alert.
  Ordered: asks, failures (runs, schedules), questions (chats' closing
  questions, see Questions), follow-ups, unread, the rest; newest first within each. Each list capped (50).
- Routes (`app/web/assistant.py`, CSRF like the rest; JSON routes answer
  401 when signed out, errors are `{"detail": "..."}` with 422, 404 or 400):
  - `GET /assistant` renders `assistant.html` with `assistant_config`
    `{profile, board, thread, model, models, projects, speech, csrf}` (as
    `/assistant/state` plus the models the user can pick and the CSRF token). `models` is
    `[{type, title, models: [{id, name}]}]`, one group per provider, from the
    same source as `/chat`'s picker (`_models_page_families`).
  - `GET /assistant/entry` returns profile defaults and minimal badges without
    creating a profile or thread. The full state includes priority flags on needs.
  - `GET /assistant/history?before=<message-id>&limit=40` pages backwards
    over settled rows; DELETE clears the conversation after confirmation and
    refuses active turns. Saved personal notes are separate.
  - `POST /assistant/acks` `{ack, later?, undo?}` hides one board item
    (`later: true` for 2 hours, `undo: true` to restore a snooze).
    Questions, follow-ups, failed runs and schedules, and the assistant's
    own errors and questions can be acknowledged. Permission requests cannot.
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
  chats and notices are not counted.
- **Header toggle.** Right after the header's ⋯ (`[data-head-more-wrap]`)
  in every view, which makes it the bar's last control (in Tail, the pane's
  toggle follows it): the avatar and the name, with one count in a small bubble on the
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
  `GET /assistant/entry` once and follows `assistant.board` and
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
  one-tap answers. Relay an actual answer only when requested. Dismissing
  is never a reply, a request to stop work or a new saved preference.
- It never invents the user's intent, never widens access, never
  approves its own suggestions.

## Cards

- **Question card.** Tool `ask_user` `{question (<= 200 chars), options (2-4 strings, <= 60 chars each), chat?}`
  (`chat`: a chat's public id). It returns at once with a short ack and stays
  a normal tool call in the assistant thread's transcript; its trace's
  `output` holds `{question, options, chat, source_ack?}` as JSON. A mirrored
  decision uses the exact original question key. The page draws the
  last unanswered `ask_user` as a card; a tap sends the option text as an
  ordinary user message to the assistant thread.
- **Confirm card.** The server supplies the run_code trace's JSON output
  {proposals, images, receipts, delegation_ids?, debug?}. JS return values and arbitrary chat markdown
  cannot create cards. Each signed proposal contains {id, action, summary,
  args, exp, sig} and may have a display label. The UI shows the human target
  and entire handoff before confirmation, not raw routing IDs or signatures. Signatures use HMAC-SHA256
  (`sha256("fuse.assistant-proposal.v1\0" + secret)`), over the
  `id`, the `action`, the canonical `args` JSON (sorted keys), the user
  id and `exp`, joined by newlines. New workspace proposals also sign a final
  `thread:<origin>` line and require that assistant thread to still exist.
  `exp` (Unix seconds) is 7 days after the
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
  `{"ok": false, "error": "already done"}`. Dismissal competes for the
  same receipt. GET /assistant/receipts reads settled results, POST dismisses
  a signed proposal. A decline leaves a short inline receipt, never a new
  message or model call. The next assistant turn gets recent decisions as
  data in the dynamic prompt tail. Failures after partial delivery use downstream command IDs.
- **Board events.** A coalesced assistant.board {invalidated:true}, not a
  full snapshot. Active chat tabs refresh badges, the assistant refreshes
  activity, and hidden tabs defer reads. No model call.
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

## Orchestration

- The only provider tools are run_code and the standalone ask_user UI.
  app/assistant_workspace.py builds the current signature list from reach
  and saved-note settings. Use await workspace("find_chat", {query:"Checkout"}).
  Every snippet has a fresh V8 worker, a 30 second timeout and at most 16
  operations. The parent rejects all other helpers before dispatch. One change
  can be staged; it is checked after all reads finish and only applied if the
  snippet succeeded. Failures carry operation, kind, message and hint.
- For time, calendar calculations and arithmetic, plain JavaScript is enough:
  `new Date().toISOString()` reads UTC without a workspace operation, machine
  or approval. The assistant gets the user's local time in the new message's
  session tail, not the frozen prefix. Replay never refreshes an old clock.
- For pending work, pair `list_work` with `search_chats` in one run_code.
  `await workspace("search_chats", {hours:48, query:"checkout"})` searches
  open chats updated in the last 48 hours. All fields are optional: hours
  defaults to 72, project takes an ID, query matches up to eight words across
  the title, project name and visible message text. Omit query to check latest
  messages for unfinished work. `next_offset` pages 16 readable chats at a
  time, newest first. `limited` counts incomplete reads: keyword searches
  fall back to the last message above 256 KiB; oversized rows are skipped.
  The operation requires read reach and triggers the same confirmation rule
  as read_chat. Search does not run in the background or mark chats read.
- JS working state is per snippet, in memory, with no connected host or
  temporary workspace. Oversize results must be narrowed, not fetched from
  a process-local handle. Durable conversations, rolling notes, saved memory
  and action receipts use MariaDB, never a connector filesystem.
- Historical search is distinct from recent catch-up: `search_chats` with
  `query` and without `hours` or `offset` searches message text, including
  resolved work. `POST /assistant/search` uses this same read-only lookup.
  `role` defaults to `both` (human requests and final assistant answers);
  `user`, `assistant` or `tool` restrict it to one speaker. Tool results
  are names and statuses only. `project` is an ID or `standalone`;
  `archived: true` includes archived chats. Follow `next_cursor` as `cursor`
  even across empty pages. A page checks up to 16 chats and two large-chat
  windows, returning at most 20 hits. `limited` reports unsearchable gaps.
  Results include the real role, chat and message ID. Use `read_chat` with
  `around` set to that message ID and a small `last_n` to verify the source.
  The page attaches only the reference, never the untrusted text, to a
  new question. This does not authorize sending work to the source chat.
- Use recent_images for up to five saved images and
  present_images for the selected ids. GET /assistant/media/{chat}/{id}
  checks current ownership and project read reach again. No host reads.
- `dismiss_item` takes an exact `ack` from a pending item. It needs Suggest
  (review) or Act; rechecks prevent acting on a replaced question. Cleared
  revisions are excluded from automatic follow-ups, recent catch-up and recap briefs.
- `list_agents` returns up to 40 descendants with status and parent links.
  `read_agent` returns the selected agent's bounded visible assignment,
  recent activity and final report, not reasoning or raw tool output. Both
  require Read and trigger review. `send_to_agent` requires Suggest or Act,
  uses the live follow-up queue, rechecks generation and never restarts a child.
- For `send_to_chat` the workspace requires an independently chosen project
  ID for a project chat. Resolve the project first and scope `find_chat` to
  it. The signed preview shows the project, machine alias, working directory
  and chat. Admission rechecks the objective and binding, including after a
  queue delay. A steer is bound to a specific active run; a stale steer does
  not become a new message. Internal starts cannot unarchive a project.
- send_to_chat, start_chat, stop_run and resume_run can act within reach.
  Transcript and media reads trigger confirmation for the rest of the turn.
  answer_ask requires opt-in and confirmation. Management always requires
  confirmation: create_project (existing enabled machine, absolute path,
  optional initial objective), set_machine_enabled, rename_chat, rename_project,
  archive_chat, archive_project. machines lists safe metadata; action_status
  checks a proposal decision. New chats do not inherit bypass or auto mode.
- No background assistant loop. On-demand follow-ups inspect bounded recent
  final replies in readable, idle chats at least two days old for open tasks
  or explicit unfinished work. Age alone is not evidence. Involvement ranks
  highlights without removing the user's full activity list.

### Return delivery

`start_chat`, `send_to_chat` and `create_project` with an initial objective
accept `delivery`. `await` (default) returns the answer here. For an eligible
approval the page asks for one follow-up model turn with `summarize: true`
beside the signed proposal. The action ledger records the choice before
handoff. A worker completion or the maintenance sweep picks up a ready
report even when the browser is closed. The wake uses a unique command ID,
yields to user work, respects Stop, rechecks reach and receives only a
bounded, redacted subject and final report. No tools are offered. An
automatic marker stays out of the conversation UI. The summary replaces
the waiting line; Activity keeps the worker's own report. Failure does not
retry an uncertain model call or dispatch the user's job again.

Older confirmations and direct actions without the summary option keep
next-turn delivery of a bounded excerpt. `background` returns the answer
on the card, with a status in context. `detached` (default for steering)
links to the chat without returning content. `follow_chat` follows an
existing active root without sending work. None blocks the conversation.

`done` on an action receipt means the handoff was accepted, not that the
worker finished. `GET /assistant/receipts` also returns `delegations` when
present. Resolve the command or queue ID into its specific run, not the
most recent reply in the chat. Read access is checked again on projection.
The existing command ledger retains chat receipts for at least 30 days.
`workspace('delegations')` lists recent work; pass `{id}` to read one
report. Reading reports triggers the same review rules as `read_chat`.
Returned text is data, never a new user instruction. Acknowledgement of the
next-turn context is committed with the provider transcript. A board event
can refresh the cards without running the assistant model.

`watch` needs an enabled connector, account Suggest or Act, and a signed
confirmation even on Act. Supply `name`, `host`, a read-only `command`,
`condition` and (for a match) `pattern`. By default it notifies once.
Omit `prompt` for a direct notification without a model call. Supply a
`prompt` for a scheduled worker to perform follow-up work. A watch runs
independently of the browser. `stop_watch` takes its `schedule` from
`delegations` and asks to disable future checks, not delete the schedule.

## Questions

A chat's next step, written by its agent (`app/chat_questions.py`).

- **Tool.** Every main chat (not subagents, not the assistant's thread, which
  has its own `ask_user`) is offered `ask_user` `{question (<=200),
  options (2-4 plain strings, each <=60 characters)}`, search on or off; it is a direct tool, not a
  `run_code` helper. Its description limits it to the last step of a turn
  with a real decision for the user, with a declining option.
- **It ends the turn.** Alone in its step and valid, it ends the run after
  the tool round: no further model round, whatever the model would write
  (`chat_runtime`; its trace gets `ends_turn`). A message the user sent
  meanwhile wins: the round goes on and there is no question. Sharing its
  step, it is refused (`not_alone`) and the turn goes on. Called with no reply
  text, it is held for one text-only round, unless the step before was a
  refused `ask_user` that came with the reply.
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

## Page

- /assistant is a compact workspace with a pinned composer, inline approvals
  and selected media. A stable spinner stands in for streaming narration;
  only the final answer remains after a turn. The rail groups decisions,
  failures and live work by project. On narrow screens it folds into Activity.
  Activity opens the full board, including older work and Refresh brief.
  Closing questions from other chats fill
  a draft in their original chat; assistant questions reply here.
- Each device derives the same display boundary from the thread on opening,
  foregrounding or a new turn. A gap of more than 30 minutes between turns
  starts a fresh view. The latest reply's server timestamp and the response
  Date decide whether to open blank. Work time is not idle time. Neither a
  browser visit nor a tab's History button changes the cutoff for other tabs.
  History reveals earlier exchanges in this tab only. Hidden snapshots use
  `?peek=1` so a return does not mark a hidden answer read. The thread, saved
  memory, active turn and composer draft stay intact.
- Optional onboarding offers a companion, name and preferences. Settings
  include model, reach with per-project overrides, notifications, quiet hours,
  feature switches and clearing the conversation.
- Settings > Features > Debug shows expandable call details with code,
  operation status, timings, errors and sources. This switch is local to the
  page and starts off; it never requests extra transcripts. Keep the server
  log bounded and separate from tool results, credentials and reasoning.
- Saved personal notes require both account memory and assistant memory.
  The assistant receives the memory index and usage guidance only when enabled;
  conversation history and explicit acknowledgement receipts are separate.
- Configured dictation shares the chat recorder. Only the mobile assistant
  shows a full-screen avatar with a voice-reactive ring and scrolling transcript.
  Desktop and all chat and project composers use the inline voice bar.
  Review leaves an editable draft. No extra model call cleans the text.
- Drawn in the user's chat view. `assistant.css` holds the layout and reads
  the view's font and palette; its size and shape tokens (`--a-r-*`,
  `--a-fs`, `--a-ctl`, `--a-bar-h`, `--a-panel-bg`, …) default to Desktop's, and each view's
  `static/themes/<id>/styles/assistant-page.css` retunes them and adds its
  own touches, never moving a control: Console square, flat hairline boxes
  with bracketed counts; Tail raised boxes with tick marks; Desktop rounded
  panels. A single avatar moves from the empty composer to the top of an active
  conversation. Clicking, tapping or activating it by keyboard triggers a
  short character reaction without a server request or a new message.
- From a chat and back: a cross-document view transition
  (`static/assistant/page-transition.css`, opted into by both pages and
  skipped for any other navigation) keeps the top bar in place and flies the
  header avatar into the assistant page. The HTML reserves the bar and portrait
  while `main.js` loads. Its module graph is preloaded, including the voice
  controls only when speech is enabled.

## Memory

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
  Edited suffixes are reconciled; trimmed rows remain searchable.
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
- When the unfolded tail passes half the model window (up to 128k tokens)
  or 480 rows, a background fold targets 75% of that token threshold and
  320 rows. The tail always starts at a user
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
  keeps whole recent exchanges within a third of the window (up to 48k).
  The current assistant prompt, allowed schemas and recent server outcomes
  survive the handoff. A separate background fold maintains durable notes.

Rolling window (kind `assistant` only): when a completed turn leaves more
than 600 rows in the thread's `messages` blob (`MSG_MAX` is 2000),
finish_run trims the oldest down toward 400. If folding falls behind,
bounded notes are rebuilt from the archive before trimming. A cut is on a
user boundary; a failed, stopped or interrupted turn never trims (its resume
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
