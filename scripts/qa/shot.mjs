#!/usr/bin/env node
// The QA browser. Signs in to the dev instance as the QA login (an admin whose
// chats are made up: scripts/qa/dev_qa_account.py), opens a page, runs your steps
// and writes what you shot as one PNG. Open the path it prints with read_file.
// Every request that is not a GET is aborted, so a run changes nothing and any
// number can run at once.
//
//   QA=/root/fuse-dev/scripts/qa/shot.mjs
//   node $QA --find ornith                                        the selector of whatever shows that text
//   node $QA --view all --shot '[data-chat-form]'                 the composer in all three views
//   node $QA --thread rows --open-rows --shot '.chat-step.is-console-call'   one call row of a QA chat
//   node $QA --tree dev,/tmp/worktrees/NAME --shot '[data-chat-form]'   dev next to a worktree
//   node $QA --page /usage,/admin/users --size 1440xauto          whole pages that are not the chat
//   node $QA --click '[data-chat-input]' --type / --shot          type "/" and shoot what opens
//   node $QA --thread rows --eval 'document.querySelectorAll(".chat-step").length'   measure, no image
//
// Where. A comma list gives one labelled cell per combination, all in one image:
//   --list              print the QA chats and stop
//   --thread TEXT       open the QA chat whose title contains TEXT (any case)
//   --page PATH[,PATH]  open another page: /usage, /settings, /admin/users ...
//                       Default: /chat with no chat open
//   --view V[,V] | all  console | tail | desktop (default). Chat and the
//                       settings pages; sign-in and artifact pages are drawn
//                       one way and shot once
//   --tree DIR[,DIR]    serve /static from this checkout: a worktree's JS and
//                       CSS before they merge. "dev" is the dev tree itself.
//                       Templates and Python always come from the dev instance
//   --size WxH[,WxH]    viewport, default 1440x900. WxAUTO is as tall as the
//                       page needs, so nothing scrolls
//   --touch             a touch screen (no hover, coarse pointer, overlay
//                       scrollbars that take no width), not a mouse;
//                       with --size 390x844 a phone. A phone shows the chat
//                       list over /chat until --thread opens a chat
//   --zoom N            N device pixels per CSS pixel (1 to 4), to read small things
//   --fake NAME[,NAME]  a live state, made by rewriting what the page reads from
//                       the server. Nothing runs:
//                         running  the last reply is still being worked on: status
//                                  line, clocks, a call still running (use with
//                                  --thread "live command", or "live code" for
//                                  a run_code whose calls are still running)
//                         compacting  the chat is being compacted (from any tab,
//                                  or a reload in the middle): the status line
//                                  says so; with running, mid-turn
//                         ask      a pending permission prompt
//                         asks     three at once (a command, a subagent's file write,
//                                  a file read outside the project): the 1 of 3 card
//                         skill    a skill's script files waiting to be copied to a
//                                  machine: one made by Fuse, one from GitHub (with
//                                  asks, the other three as well)
//                         env      a command asking to use an environment secret
//                         secrets  the Protect secrets window: detected values the
//                                  turn waits on (use with --thread)
//                         error    the last reply failed at the provider
//                         agents   the agents pane (Desktop inspector, the work
//                                  strip elsewhere) lists made-up subagents: running, done,
//                                  stopped, failed (use with --thread subagents
//                                  or --thread "live agents")
//                         waiting  two subagents and a command still run while the
//                                  chat rests (use with --thread "QA · Compacted",
//                                  just compacted by hand, or "QA · Auto compaction")
//                         queued   messages wait in the composer's queue: the chat's,
//                                  and an open subagent's (its first is being read).
//                                  Use with running; the subagent of "QA · Subagent
//                                  media" opens with --click '[data-open-agent]'
//                         followup  the main agent's message waits for the open
//                                  subagent's next step (use as queued, with running)
//                         stats    every chat is a project on the made-up machine
//                                  qa-box, whose stats socket answers in the page
//                                  with a sample a second. --eval "__qaStats.mode
//                                  = 'busy'" (or 'hot') raises the load;
//                                  __qaStats.stop() ends the samples (the card
//                                  goes stale 7 s later)
//                         dictation  the composer has a mic (dev has no speech
//                                  server, so its pages have none) that hears a
//                                  steady made-up voice: --click '[data-chat-mic]'
//                                  opens the live overlay and words land in the
//                                  box. The mic's markup is --tree's template
//                         call     voice calls are on, with a made-up server and
//                                  a silent microphone: --click '[data-chat-call]'
//                                  starts one. --eval "__qaCall.hear('…')" is the
//                                  caller's words, __qaCall.say('…') the reply
//                                  (it plays for 30 s), __qaCall.push({type:
//                                  'notice', text: '…'}) any server message,
//                                  __qaCall.mic(0.2) sound at that loudness
//                         pool     the chat was served by shared Claude pool
//                                  account "Claude plan 2" (5-hour 42%, weekly
//                                  18%, Fable weekly 61%, moved from plan 1 at
//                                  its limit; five accounts, sharing with
//                                  sharers): the plan gauge beside the model.
//                                  --click '[data-pool-toggle]' opens its card,
//                                  then '[data-pool-sharing]' its sharing panel
//                                  (saving is refused: writes are aborted)
//                         pool-next  pool, plus a pick waiting for the turn's
//                                  next request (qa.tester, "next"); with
//                                  running, its card offers Stop turn and switch
//                         balance  the chat's model is an OpenRouter key that
//                                  reports only money left ($14.20): the gauge
//                                  shows the amount; its card has no sharing
//                         terminal the terminal's machines (qa-box, a Windows
//                                  win-box with three shells, an offline
//                                  old-vps), its sessions and its socket answer
//                                  in the page: a made-up shell with colour
//                                  samples and box drawing that echoes typing;
//                                  "top" + Enter draws a full-screen frame (q
//                                  leaves). --click '[data-terminal-toggle]'
//                                  opens it (with stats, on the chat's project).
//                                  --eval: __qaTerm.push(text) writes to it,
//                                  __qaTerm.frame() the full-screen frame,
//                                  __qaTerm.close(code) ends the socket (4410
//                                  exits the shell; 1006 reconnects);
//                                  __qaTerm.sent, .acked and .size say what
//                                  the page sent
//   --trace JSON        with --fake running: the reply's running calls become
//                       these (an object, or an array of them), running unless
//                       they say otherwise. A call with "parent": true is made
//                       by the first one, a run_code. E.g. '{"name":"read_file",
//                       "path":"/srv/demo/app.py"}', or '[{"name":"run_code"}]'
//                       for a run_code before its first call
//
// Steps, run in the order given, once per combination, with a real mouse and keys:
//   --find TEXT         print a selector for each visible element whose text,
//                       label or name holds TEXT, and for what it sits in
//                       (its row, its menu): how to learn what to --shot
//   --click CSS         click the first visible match; fails if something
//                       else lies on top of it
//   --click-in 'FRAME|CSS'  click CSS inside a frame (an artifact page, e.g.
//                       '.chat-artifact-inline-frame|.cx-use'); page script
//                       cannot reach into one
//   --rclick CSS        right-click it and print what a menu would hold, since
//                       headless Chromium draws none: {menu: "page" (the
//                       page drew its own) | "browser" (the browser's, or
//                       Fuse Desktop's: Paste when field, Copy when there
//                       is a selection), on, field, selection}
//   --drag 'CSS|x,y,x,y'  press, move and release the mouse between two
//                       points of the element (fractions of its box; with no
//                       points, across its middle): selects text. For
//                       --rclick, --hold and --tap 'CSS|x,y' is one point;
//                       'shift:CSS' holds Shift for --rclick and --drag
//   --hold CSS          with --touch: a finger held 900 ms; prints as --rclick
//   --tap CSS           with --touch: a finger tap
//   --swipe 'CSS|x,y,x,y'  with --touch: a finger moved between two points
//   --clip TEXT         let the page use the clipboard, and put TEXT on it
//                       ('' only allows). Read it back with --eval
//                       'navigator.clipboard.readText()'
//   --edit NAME         copy, cut, paste or all (select all) on whatever has
//                       the focus, as a menu's Copy or Paste would
//   --hover CSS         move the pointer onto it
//   --type TEXT         type into whatever has focus (click it first)
//   --key KEY           Enter, Escape, Tab, ArrowDown, a, Control+k ...
//   --wait CSS | MS     until a match is visible (5 s at most), or that many ms
//   --open-groups       open every folded work line of a chat
//   --open-rows         open those and every call row, in a group or on its own
//   --eval JS           run page script and print what it returns (a promise is
//                       awaited)
//   --shot [CSS]        one cell: the first visible match, or the viewport. An
//                       element taller than the area it scrolls in (a long
//                       transcript) is shot whole; a box that scrolls its own
//                       content (a menu with a fixed height) is shot as shown
//   --pad N             N px of what is around the element as well (default 0):
//                       after a --shot for that shot, before the first for all
//   With no --shot, the viewport is shot after the last step, unless the run
//   only reads the page (--find, --eval): then no image is made.
//
// Output:
//   --out FILE.png      where the image goes. Default: /tmp/fuse-qa/, which this
//                       tool owns and clears of PNGs older than an hour
//   --toasts            keep toast notices in the shot (hidden by default)
//   --motion            let the page animate (reduced motion is emulated by
//                       default so shots are stable); for checking motion
//   --live              let writes to /chat/* through, so steps can send a
//                       message: --click '[data-chat-input]' --type hi --click
//                       '[data-chat-send]' --wait 20000. A real run on the GPU
//                       server: keep prompts tiny. It can use fetch and web
//                       search, not shell or file tools, and leaves a chat
//                       behind: reseed with scripts/qa/dev_qa_account.py
//   --base URL          the dev instance, default https://127.0.0.1:8088
//
// read_file scales down an image side over 2048 px, so a tall shot is cut into
// parts and a big sheet into pages (-1.png, -2.png). Exit 1 on failure, 2 on a
// bad option; the page's script errors are listed. The browser work is the
// qa-shot skill's core (app/bundled_skills/qa-shot/scripts/shot.mjs); this file
// and fuse-setup.mjs add Fuse's login, views, chats and fakes. Tracked on dev,
// never released to main; the login stays in data/.
import { main } from '../../app/bundled_skills/qa-shot/scripts/shot.mjs';
import setup from './fuse-setup.mjs';

await main(process.argv.slice(2), setup);
