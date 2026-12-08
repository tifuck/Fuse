---
name: create-task
description: Plan a Fuse task and propose it for the user to confirm. Use when work should run later, on a schedule, or when something happens on a user's machine.
argument-hint: what should happen, and when
metadata:
  category: Agent
---

# Create a Fuse task

A task is an unattended run that starts later: once at a time, on a repeating schedule, or when a check on one of the user's connectors sees something (a watch). It is not for waiting inside this chat: for that, use `monitor`.

## Interview

Ask only what the request leaves open, in one short round:

1. **What each run does.** The run does not see this chat, so its prompt must stand alone.
2. **When.** Once at a date and time, repeats (daily, weekly on chosen days, every N minutes, cron), or on an event. Times are in the user's time zone: ask for it if this chat does not show it, and pass it as `trigger.timezone`.
3. **For an event:** which connector can see it, and the cheapest read-only check command that prints something decisive (`grep -c ERROR /var/log/app.log`, `systemctl is-active app`). No side effects.
   - Condition: `match` or `no_match` (a regex on the output), `changed` (output differs from the last check), `exit_zero` or `exit_nonzero`.
   - How often to check, and a cooldown between runs it starts.
4. **When to stop.** An end date, a maximum number of runs, or once.
5. **Where it runs.** A chat of its own, or a project session.

## Propose

If `propose_task` is not loaded, call `search_tools` with query `tasks` first. Then call `propose_task`.

The result says **not saved**. The user confirms the card in this chat. Never say the task is saved or scheduled until the card says Saved. To change a draft, propose a new one; after saving, the user edits it on the Tasks page.
