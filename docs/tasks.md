# Tasks

A task is an unattended LLM run that starts later: once, on a schedule, or
when a watch's check sees something. The Tasks page (`/tasks`) lists them;
the model drafts them in chat with `propose_task`.

Code: `app/schedules.py` (tasks, fires, the clock loop),
`app/task_watches.py` (watch checks), `app/task_proposals.py` (in-chat
drafts), routes in `app/web/schedules.py`, page `templates/tasks.html` +
`static/schedules.js`.

## Triggers

- **once**: one instant (`once_at`), then the task turns off.
- **every**: any whole-minute interval up to 30 days.
- **cron**: daily and weekly builders compile to cron; custom cron too.
- **watch**: never fires by the clock (`next_fire_at` stays NULL). See below.

Every kind but once can stop at `ends_at` or after `max_fires` runs.
`fire_count` counts automatic fires that started a run (not manual runs,
not skips) and is updated in `_finish_fire`'s locked transaction. Turning a
task back on resets it.

Floors: 5 minutes between runs, 15 when the task can code (project target or
`allow_coding`). At most 30 tasks per user, 10 of them watches.

## Watches

A watch runs a check command on one of the user's **connector** machines
(`auth_type='agent'`; SSH hosts are refused: no vault key when nobody is
signed in) every 1 minute to 1 day, through the connector's exec op. The
server schedules the checks and evaluates the result, so no connector
release is needed and a check survives a server restart.

- Conditions: `match` / `no_match` (regex on stdout lines), `changed`
  (stdout hash; the first check and any edit to the check only set the
  baseline), `exit_zero`, `exit_nonzero`.
- A hit starts the run via `schedules.fire_event` (slot `event:<fire id>`,
  trigger `watch`), outside the cooldown. A hit whose run did not start
  (capacity, overlap) keeps the old baseline and fires on a later check.
- Event fires never move the clock, are never retried by the scheduler, and
  `reconcile()` closes a stale queued one.
- The check output reaches the prompt as `{{event}}` (appended when the
  prompt does not use it), inside `<watch_event>`, with secrets redacted,
  and the prompt header says it is untrusted data.
- Failures (offline connector, timeout) back off up to 15 minutes; at 5 in a
  row the task shows as failed and one push goes out; a good check clears it.
- More than 24 fires in 24 hours pauses the task and pushes.
- Deleting the machine pauses its watches.

The check command is approved once, on the card or in the form, and then
runs unattended, so `permissions.check_probe_command` refuses anything that
changes the machine, sends data, prints credentials, runs fetched or inline
code, writes files, or reads secret paths. The check directory is refused too
when it is a secret path, holds control characters or is over 400 characters.
Both are checked at save time and before every check.

## Drafts in chat

`propose_task` (search_tools pack `tasks`, interactive top-level turns
only, like `propose_skill`) validates the draft like a real task and
stores it in `task_proposals` (24 h TTL, 8 pending per user, 3 per chat).
The chat shows a `task_save` card; Confirm creates the task, Discard drops
it. The bundled `create-task` skill guides the interview.
