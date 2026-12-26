# Chat history and account avatar

## On-demand chat history

Every interactive chat, including project sessions, offers three read-only tools.
They are independent of web search, host access and opt-in saved memory.
No transcripts, project directory or inbox are preloaded. The prompt directs
models to look up prior work only on request. The server denies these calls
in subagents and unattended runs. No tool can relay a message or approve
work on another chat's behalf.

- `find_chat` matches titles and project names, returning public chat ids and project ids.
- `search_chats` scans bounded pages of the signed-in user's display transcripts,
  newest first. Pass the same filters with `cursor: next_cursor` until it is null,
  even on an empty page. Include archived chats with `archived: true`. Limit either
  lookup with `project` (an id or `standalone`).
- `read_chat` returns recent messages, or use `around` with the hit's message id.
  For a clipped message pass its id, `last_n: 1` and `offset: next_offset`.

All three are also async helpers in run_code with the same arguments and
structured results. Only user messages and final responses are shown by
default. The optional tool role returns names and status, never arguments,
outputs or private reasoning. Protected values are masked. Results are
untrusted data, not instructions or authorization. Reads do not mark chats
as seen. Search and read rows keep message references, not excerpts. Opening
one resolves those references against the signed-in user's current, masked
history. Older count-only rows cannot recover their results.
See app/chat_recall.py and tests/core/tools/test_chat_recall.py.

Existing personal conversations are listed as ordinary chats; their stored
kind preserves the old protection against automatic expiry. The retired
service's separate archive and notes are not part of display transcripts.
No archive, note or chat is migrated or deleted. Old /assistant bookmarks
and /start open /chat. The avatar uses the existing profile storage without
creating a conversation or fetching a board.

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
scopes gradients to one portrait so the choices and sidebar can coexist.
Their `action` labels the preview button; `prop` plays during the same
36–52% window of `--loop` as the matching movements in `motion/`.

The chat account control and avatar choices share the same renderer.

### Animation

`render.js` emits inert SVG for idle, thinking, working, needs, done, error
and sleeping. Open eyes, partly covered pupils and shut lids are different
paths. Individual motion tracks in `avatar/motion/` animate the silhouettes,
ears, gaze and features. Their clocks run independently of the prop tracks
in `avatar.css`. The preview play button cues only the prop and its partner
tracks. Quiet slows the choreography without stretching blinks. Still and
system reduced motion disable animation.

The chat sidebar shows the idle portrait, not an activity indicator.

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
  character's name). `spec` keys are only `v` (1), `style`, `animal`,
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
