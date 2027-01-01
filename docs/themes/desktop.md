# Desktop theme: UX spec

A native coding-app window: quiet chrome, a centred transcript, a floating composer and an inspector of cards. Minimal, monochrome, one accent. No third-party branding. Markup and CSS live only in `static/themes/desktop/` and `templates/themes/desktop/`; the runtime finds elements by `data-*` hooks only. Check every change with screenshots of the running page in this view.

## Global rules

- **Type:** 13–13.5px chrome, 15px/1.6 prose, 12–12.5px meta. Text colours are `--dk-text` or `--dk-mute` (≥4.5:1 on every surface). `--dk-dim` is for icons, borders and disabled states only, never text under 14px. On the default palette `--dk-dim` is at least `#8a8a8a`.
- **Icons:** one set, 16px box, stroke 1.4, `currentColor`, centred in square buttons. Icon buttons rest at `--dk-mute` (≥3:1), hover = 6% mist fill + text colour, on (`aria-pressed`/`aria-expanded`=true) = `--dk-sel` fill. No accent colours or shadows on chrome buttons. Buttons share `--dk-ctl-r` (6px), list and menu rows `--dk-row-r` (7px); hover fills (`--dk-hover`) apply only under `(hover: hover)`, a press is `--dk-press`. One accent, `--dk-accent`.
- **Targets:** ≥28px on pointer devices, ≥36px at ≤800px or `(pointer: coarse)`, never under 32px at ≤480px. Grow the hit area with padding or `::after`, not the glyph.
- **Focus:** every control shows `:focus-visible { outline: 2px solid var(--dk-accent); outline-offset: -2px }` (inset, so no container clips it; links in prose sit 2px out) at ≥3:1. A hairline handle (sidebar resize) gets a 2px bar on focus.
- **Escape** closes exactly the topmost layer (popover, menu, sheet, drawer, in that order) and returns focus to its trigger. Where the runtime does not, the theme's `chrome.js` handles Escape in the capture phase for its own popups (context ring, account, row, title and ⋯ menus) so the drawer under them stays open.
- **Breakpoints** (one set, every file): ≥1040 docked panels; 801–1039 the inspector is a viewport-anchored overlay; ≤800 sidebar drawer + inspector modal sheet; ≤480 phone. The top bar adapts to its own width (container query), not the viewport.
- **Never:** horizontal page scroll; text past the viewport (code, diff and stdout scroll inside their block, with a visible edge); a panel opening by itself.

## Top bar (36px, one row)

- Phones (≤800): no hairline, the canvas colour, a two-line menu glyph for the drawer and the title alone at 16px/600. The drawer has 12px margins, 48px action rows with 20px icons over a rule, 46px chat rows at 16px with no age column, and a 36px avatar.
- Bar geometry (shared by both new themes and matching Console): 36px tall with its hairline at y=35 (45px on phones, a 44px row plus the line). The sidebar head has the same height and continues the same hairline, and its controls sit at the bar's control line. While the sidebar is open its collapse control sits at the head's right edge; collapsed, the expand control is the bar's first control at the left edge, on the spot the sidebar's own toggle uses.

- Left: sidebar toggle (only while the sidebar is collapsed or a drawer) · breadcrumb: folder icon, project or "Chats" (`--dk-mute`), "/", title ▾ (`--dk-text`, 500, 13.5px).
- The title is the only flexible item: `flex: 1 1 auto; min-width: 6rem`, ellipsis, full title in `title`. Crumb pieces clip their own overflow; nothing paints over the icons.
- Right, in the order every view uses, only what the transcript on screen has: **Todos** (while a list exists; it opens the plan in Activity) · **Images** · **Artifacts** (each with its count) · **Activity** (while it has agents, commands or output, or is open) · **⋯** (a square, borderless control at the far right). In a subagent's view, Todos, Images and Artifacts count that subagent's. Below 640px of bar width, Images and Artifacts move into ⋯.
- No back/forward and no Chats|Code segment in the bar (the sidebar owns those).
- **⋯ menu**: the runtime's (`static/chat/headmenu.js`, the same in every view; `role=menu`, arrow keys with wrap, Home/End, Tab or Escape closes and refocuses ⋯, rows 32px, 40px on touch), words only here: (Images · Artifacts on a narrow bar) · Web search (checkbox item) · Code mode (in a project; opens its card) · separator · Terminal · Context · Skills · separator · Appearance · Alerts (only when push is supported) · then Desktop's own: New chat · Open project… · Command output · Backdrop `/theme` · Light mode (checkbox item) · Tasks · Projects. A sheet opened from ⋯ returns focus to ⋯ when it closes.
- **Title menu** opens anchored under the title (Rename, Pin, Fork, Archive) with `aria-expanded`, works with the sidebar collapsed, and returns focus to the title.

## Sidebar

- Head (the bar's height and hairline): Chats | Projects segmented tabs (28px, selected = subtle fill), then filter (Projects tab only), search and collapse pushed right.
- Action rows 28px, 14px icons, 13.5px text: New chat · Scheduled · Backdrop.
- Search opens as a 30px field with one × (no native cancel button); first Esc clears, second closes.
- Projects-tab sort and filter: the head's filter button opens one menu (`static/themes/filter-menu.css`, the same in every view), as wide as the rows: a Sort switch (Most recent | By project) over the projects, which scroll under it (All projects, then each project's icon, name and machine), the current one checked. The button turns `--dk-link` while the list is not the default.
- Section headers: 12px/500, sentence case, `--dk-mute`, never two in a row. Pinned (if any), then Recents.
- Rows 28px (44px at ≤800), radius 7: a fixed 14px lead slot (idle ring, running = pulsing 6px dot, unread = accent dot, or the project mark), the title (one line, ellipsis, full title + date in `title`), selected = `--dk-sel`. No counts. The ⋯ button shows on hover/focus at 24px in a reserved slot; on touch it is always visible at ≥36px.
- Footer: Archived as a quiet row without a count ("← Back" while on); the account row (avatar 24, name, chevron) plus a 28px sun/moon button. The account menu anchors to the footer and opens upward fully inside the viewport.
- Over a wallpaper: ≥96% opaque panel with blur.

## Transcript

- Column 44rem (prose 680px); 20px phone gutters. Headings h1 1.4em … h4 1em, weight 600, never smaller than body. Links blue (no underline until hover). Inline code: small pill. Code blocks radius 10 with a hairline header and a Copy button (28px, 36px at ≤480). Tables: hairlines, `th` muted at ≥4.5:1.
- User message: right-aligned pill, radius 18, padding 8px 14px, max-width 75% (85% at ≤800), clamped to 6 lines with "Show more"/"Show less".
- Under every settled reply, in order: prose → recap (same left edge and font as prose, 0.92em, `--dk-mute`) → action row, always shown: copy (the whole reply's markdown) · fork · pin · read aloud, then "Just now" (full time in `title`), then work time. A turn that failed, was stopped or still waits on subagents says so before the time. Icons 14px in 28px buttons. In a subagent view only copy and read aloud.
- Thinking: one muted italic line (≥4.5:1), collapsed by default.

## Tool rows and events

- Anatomy, one row: `[12px icon] Verb argument …… result [caret]`. Verb sans 13px/600; argument mono 12px in a chip, truncated (middle for paths) with the full value in `title`; result right-aligned, `--dk-mute`, `max-width: min(50%, 56ch)`, ellipsis + `title`; `+N` green, `−N` red. The result never moves when the row opens; at ≤480 it drops to its own line.
- Icon colour carries state: done = dim, running = live blink, failed = fault, stopped = idle. Notices and reports keep a state dot.
- Caret on every expandable row and only there; hit area ≥24px (≥32px at ≤480).
- Collapse: finished calls between two prose blocks fold into one summary line ("Ran 2 commands, edited 3 files +88 −4 ▸"), chevron after the text and outside the ellipsis, never clipped. Running calls, the newest call while live, failures and subagent launches stay on their own rows. Opening a summary lists one-line member rows; output, diffs and file bodies open from the member row only (max 16rem, scroll inside).
- Agent blocks are foldable; child rows are buttons that open the subagent.

## Inspector

- **Open policy:** closed by default. Opens only on a user action (the Activity button, Todos in the bar, Command output in ⋯, opening an artifact). The open/closed choice is saved per user in localStorage and survives reloads, thread switches, breakpoint changes and subagent navigation. New agents, jobs, todos and edits never open it: they put a dot on the Inspector button (and on the card head once open).
- ≥1040: docked column, pushes the transcript. 801–1039: overlay `min(27rem, 88vw)` under the top bar, anchored to the viewport, with a scrim; Esc/outside click close it. ≤800: full-screen modal sheet (`role=dialog`, `aria-modal`, inert page, focus moves in and returns to the toggle).
- Cards appear only with content (otherwise one quiet line): Tasks, Plan, Command output, Diff. The read-only command output page's hooks are `data-theme-output` and `data-theme-out-*` ("terminal" names the interactive terminal below). Card: radius 10, 1px line, ≥96% opaque over wallpapers; head 34px with title 13/600, mono sub in `--dk-mute`, × 28px flush right. × hides the card for that thread; new content only badges.
- Plan shows the todo list inline in its card, never as a bar at the window bottom. Diff folds unchanged runs over 6 lines, max-height 22rem, scrolls inside.
- Subagent view: an always-visible "← Main" control in the bar.

## Terminal

- Real shells on the user's machines (`static/chat/terminal.js`), not the inspector: a panel docked at the bottom, under the composer, full stage width, like an editor's bottom panel. `static/themes/desktop/terminal.js` builds it and the top-bar **Terminal** button; `styles/terminal.css` styles it.
- Head 34px on `--dk-canvas`: session tabs (rounded, `--dk-sel` when active, a dot for live/connecting/ended, a "root" badge, ×), + (machine and shell menu), Find, A−/A+, hide. The grip on its top edge resizes it; the height is saved. The composer sits above the panel.
- Body: the terminal on `--dk-side` (`--term-bg`), the code font. Ended or dropped sessions show a small card with Restart/Reconnect/Close.
- ≤800px: still docked under the composer, so the chat and the composer stay in view: 45% of what the keyboard leaves (all but 11rem while the terminal has the focus with the keyboard up), a touch grip to resize, 44px controls, and a two-row key bar above the keyboard (Esc, | ~ / -, ↑, more · Tab, Ctrl, Alt, ← ↓ →, hide keyboard; the second page has Home End PgUp PgDn Copy Paste). A long press on the screen, or Copy, shows it as plain text to select and copy. Line mode swaps the keyboard field for a plain input.

## Composer

- One floating card: radius 20 (24 at ≤800, a pill at one line), 1px `--dk-comp-line`, `--dk-comp` fill, shadow, width = column, 16px side padding (8px at ≤480). Rows inside the card: attachments (optional), the textarea at full width, the controls row.
- Above the card at card width: the chips row (host, project, branch; 24px chips), queue, permission cards, slash and `/theme` panels.
- Controls row (32px; 36px at ≤480): left `+`, permission mode as its icon (shield with a check, bolt or slash: ask, auto, bypass); right model · effort (`--dk-mute`), 16px context ring, mic, send/stop (28px round, 32px at ≤480). Nothing sits outside the card on the wallpaper.
- Textarea: 24px line box, 14.5px (16px at ≤800 so iOS does not zoom), grows to `min(40dvh, 18rem)` before a thin themed scrollbar appears. Placeholder "Type / for commands" in `--dk-mute`.
- The spell mirror always shares every metric with the textarea and is `color: transparent`; only misspelling marks paint.
- Popovers open upward from the card top and stay inside the column and viewport; at ≤800 they are sheets.

## Sheets and popovers

- Menus and popovers: `--dk-card` at ≥92% + glass blur, 1px `--dk-card-line`, radius 12, shadow `0 14px 36px rgb(0 0 0 / .4)`, padding 4px, rows 32px (40px at ≤480).
- Sheets (Context, Skills, Appearance, Projects, model picker at ≤800): `--dk-card`, radius 14, title 14px/600, 32px × (40px on phones), backdrop `var(--scrim)`; opaque in a light scheme, shadow `--dk-sheet-shadow`.
- Elements the runtime moves to `<body>` are styled from `html[data-chat-view="desktop"] body.is-chat > …`.
- Controls: switches 36×20 with a round knob, segmented 28px, ranges 28px tall with a 14px round thumb.
- `/theme`: dark panel above the composer, header "/theme · Backdrops" with a right hint "↵ apply · esc close" in `--dk-mute`, thumbnail cards with labels, selected = 2px text-colour outline + ✓, × 28px, closes on outside click.

## Legibility over wallpapers

No text shadows: a full-height pane (the stage's `::before`) behind the transcript column and the composer dock, tinted with the palette's base colour at **84%** (**80%** in a light scheme) and **no backdrop blur** (a full-height masked blur over the animated canvas is re-rendered every frame and dropped scrolling to ~15 fps). The tint is a horizontal gradient: full strength over the text only, then an ease-out fade (quick at first, then long and faint) that starts right at the content's edge, where the code blocks and the user bubble end, and runs across the whole gutter, so there is no edge and no rectangle; it spans the stage's full height, bar included, so it has no top or bottom edge either. Next to a docked sidebar or inspector the fade stops at a quarter strength, so the pane's glass never sits on a strip of bare wallpaper. The pane runs under the top bar too, and the bar's glass fades out over 14px past its edge; over a wallpaper the bars draw no hairlines. Top bar, sidebar and inspector are lighter glass at **74%** (light **72%**); composer card, chips, popovers and cards denser at **88%** (light **80%**). Under `prefers-reduced-transparency` every layer is opaque. On phones the pane fills the width. Over a wallpaper, secondary text (table headers, blockquotes, the turn's meta line, links) leans a fifth toward the body colour so it holds up on the glass and still reads as secondary. Every text sample reaches 4.5:1 (icons 3:1) over every wallpaper in the wallpaper's own scheme, the state the /theme picker produces (a light wallpaper switches to the light palette, a dark one keeps the dark palette). A scheme forced the other way with the sun switch is best effort.
