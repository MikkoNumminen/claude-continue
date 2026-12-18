# The main window — design rules

For an AI or a person changing `gui.py`. The window was rebuilt in December 2026
(audit `docs/audits/audit-2026-12-18.md`, finding T1 and the window redesign). Keep these
rules; each has a test or a reason.

## What it must show at a glance

1. **Whether it is watching.** The header: a dot and "Not watching" / "Watching".
2. **When it continues.** "CONTINUE AT" and the time, the largest text in the window
   (28 pt bold), with the time left beside it ("in 2h 13m").
3. **What happens then.** The main button says it: "Wait until 19:42, then continue".
   The line under it says it sends nothing now, or, when the time in force has
   passed, that it has ("The time shown has passed."; the button then reads
   "Continue in a moment").

## Layout

Top to bottom, left-aligned, one column:

| Row | Content | Gives way when short? |
| --- | --- | --- |
| header | status dot + status | yes (last) |
| caption | "CONTINUE AT" | yes |
| time row | entry · time left · "Use estimate" (while not watching, when there is something to go back from: a correction, a typed time waiting for an estimate, or an entry with an error while there is an estimate) | no |
| hint | where the time comes from, or the input error | yes (last when it is an error) |
| limit | "Only continue sessions that hit the limit" checkbox | no |
| limit hint | only when the setting couldn't be saved | yes |
| action | the main button, or while watching: "Watching · continues at HH:MM" + "Stop watching" | no |
| note | "Sends nothing until then." ("The time shown has passed." when the time in force has, and the button reads "Continue in a moment") | yes |
| sessions card | the Claude instances list | yes (first) |
| quota | "Keep a usage window open" | no |
| update status | version line | yes |
| footer | "How it works" link · Update · "Remove app…" | no |

The order in which text gives way is `giving_order` in `gui.run`. Controls never give
way; an empty label takes no space (`grid_remove`).

## Rules

- **One primary action**, the only element in the accent colour. Secondary buttons are
  quiet (no fill); the footer link has no colour until hovered (then the text colour).
- **Text budget**: at most 25 words of helper text in the main view
  (`TestWindowWords`): the line under the time (with a kept correction's suffix),
  the line under the switch when it couldn't be saved, the note under the action,
  the session card's heading and the update line, the longest of each together.
  Status and error reports (a failed update, a watch warning) are the state, not
  helper text. No paragraph. At most one short line per control. The rest is behind
  "How it works" (`how_it_works`) or in tooltips (shown on hover and on keyboard
  focus; the main button's follows the limit switch).
- **The time field is editable whenever not watching** (`reset_controls_state`), with
  or without an estimate. A time typed before the estimate arrives is kept and turned
  into the correction when it does (`reset_commit_state`, `settle_clock`).
- **A typed time is checked as you type** (on every key, on Enter and on leaving the
  field). The error replaces the hint, in the warning colour; the time left is
  blanked and the main button is disabled until it is fixed.
- **A time is named only when something is scheduled for it.** No countdown, and no
  time on the main button or the watch panel, while a watch is not armed (polling,
  between fires) or while a typed time waits for a usage reading to be measured
  against. A typed time settles, in the window and in the loop alike, by
  `schedule.settle_pending`: on the instant the window kept for it when that is
  still ahead and within five hours of the estimate, else on the nearest HH:MM
  (`schedule.settle_typed_time`); never onto a moment already past, and not more than
  five hours from the estimate (then the loop continues at the later of the
  estimate and the time typed: a typed time is a promise not to continue before
  it, and the window shows that time while it waits; idle, the window keeps the
  typed text with "Over 5 hours from the estimate" instead of silently taking the
  estimate). The loop reports what it
  settled on, and the window keeps that. A typed time that no window settles before
  its moment is used up then (it was the floor for the sessions' own continue): the
  loop reports a correction of 0, and the window, which keeps the instant the time
  named when typed, drops it too, so later windows use the estimate and a restart
  doesn't read it as the same time tomorrow. In the hour the clocks skip, a typed
  time runs at the later reading (03:30 at 04:30), and the field says so.
  Without an estimate a typed time means its nearest occurrence (`commit_typed`):
  one that came less than twelve hours ago on the clock has passed, and is refused
  like a past time with an estimate ("That time has passed", the text kept, Start
  disabled, and the time pending before it, with its correction, kept too). It is
  never read as the same time tomorrow, which the field could not show. "Twelve
  hours" is counted on the clock to the reading typed (`came_on_the_clock`), so it
  holds the evening before the clocks change and for a time in a skipped hour. The
  window keeps the instant the time named and hands it to the loop; while the same
  time stays pending a re-read keeps that instant, as does a reading of the same
  instant (03:30 typed for a night the clocks skip it is kept, and repainted, as
  04:30). Once it passes, at a tick or at Start, the time is used
  up (`typed_time_fate`), with its correction and the one in force (a Start that
  finds it so says the time has passed and starts nothing): with the cursor
  elsewhere, or in a field not edited, it is dropped and the field is repainted
  (empty until an estimate arrives); in a field being edited the text stays and is
  refused as above;
  behind an entry with an error, the entry and its error stay and only the time
  goes. A field holding an invalid entry keeps it, with its error and the disabled
  Start. With an estimate, a newly typed time already past is refused too; a
  correction already in force is not, as the shown time is re-committed at Start.
  "In force" is the correction last settled by Return, Start, "Use estimate" or a
  typed time settling (`field_anchor`); a key or the focus moving doesn't change it.
  *(Decision T12:)* a newly typed time more than five hours from the estimate is
  refused, measured from the correction in force.
- **Contrast** at least 4.5:1 for every text colour on the background it is drawn on,
  hover states included (`test_every_text_colour_clears_aa_where_it_is_drawn`).
  Disabled controls are exempt, as in WCAG.
- **Keyboard**: every control is reachable with Tab and has a visible focus ring
  (text colour, 1 px; the accent foreground on the main button). Escape closes
  "How it works".
  When the main button and the watch panel swap, the keyboard moves with them
  (`focus_after_swap`: to "Stop watching" after Start, to the "Fire at" field after
  Stop, not the main button, so a key held on Stop can't start a new watch), and a
  start press within half a second of a swap is ignored (`swap_settled`), so the
  second click of a double-click on Stop never starts a watch. Stop itself is never
  held back: a double-click on Start starts and stops, where a Stop dropped would
  leave a watch that sends. A start whose time is due at once can act before the
  second click lands: Stop cannot recall what has already gone out.
  If the estimate changed in the second before Start was pressed (the field and
  the button showed the old one), Start repaints and asks for another press
  (`estimate_moved_under`) rather than run on a time the button didn't show. The
  field follows the estimate unless it was edited (`field_follows`: a key that
  changed the text since the last paint, or a text other than the one painted):
  the cursor in it, as after Stop, is not an edit, and its old time is not read as
  one typed. The poll thread hands the estimate over and the window applies it at
  the top of its tick and at Start (`hand_over`, `apply_poll`), so no handler sees
  it change halfway, the field is repainted in the tick it changes, and a Start on
  an estimate that arrived since the last tick asks for another press. A
  correction being typed when it changes is read again against it, so the
  countdown and the button follow the field (a pending typed time keeps its instant,
  `recommit_on_estimate`). A Start press reads the clock once (settling,
  committing and using up a typed time see one moment; a dialog lets go of it), and
  a typed time used up at it, dropped or refused, starts nothing
  (`start_blocked_by`). A repaint keeps the cursor where it was.
- **What the time means**: before Start it is the reset (estimated, or typed).
  While watching, once the loop is armed, it is the moment it is armed for: the
  reset plus the buffer, so it moves on by the buffer at that point. Until then it
  is still the reset (with the correction), or where a typed time still pending
  settles on a window that appeared since.
  The time the button showed at Start is a floor for the watch: a continue the
  sessions start with no window waits for it, and a window whose estimate, read
  again by the watch, would fire earlier waits for it plus the buffer
  (`watch._next_plan`'s `not_before`).
  When a time in force has passed, the main button reads "Continue in a moment" and
  the note "The time shown has passed.": pressing it starts the watch, which
  continues once the buffer after that time has run, at once if it already has. A typed time not yet in force that passes is judged
  at once as Start would judge it (`refusal_on_tick`): refused ("That time has
  passed"), or, on the night the clocks go back, moved to its second reading.
- **Spacing**: one scale for the gaps between rows and groups (4, 8, 16, 24 px at 100 %;
  4 inside a group, 16 between groups, 24 before the sessions card), multiplied by the display scale
  (`ui_scale` from `winfo_fpixels("1i") / 96`, at least 1). Wrap lengths, the status dot
  and the checkbox indicator scale with it, so rows don't wrap at 150–200 %.
- **Width**: in a row with a control and text, the control is packed first, so the
  text wraps or narrows and the control keeps its width.
- **Fitting** (kept from 0.15.2): the window opens tall enough for every control and is
  measured before it is shown (`opening_size`); on a short work area, text gives way
  before controls.
- **Kept**: the app's name and its accent colour. No new brand element.

## Screenshots

`screenshots/before/` (0.15.2) and `screenshots/after/` (this design), Windows 11,
taken in a sandboxed instance that could not send, with made-up sessions: idle
(`default.png` after), watching, an input error, the smallest work area (683×336) and
150 % scaling.

## Renames (December 2026)

| Before | After |
| --- | --- |
| ▶ Continue terminals | Wait until HH:MM, then continue (or "Wait for the reset, then continue" with no time) |
| ＋ Start quota | Keep a usage window open |
| ⏹ Stop | Stop watching |
| Fire at | CONTINUE AT (caption) |
| use estimate | Use estimate |
| Idle | Not watching |
| WATCHING, WATCHING · quota | Watching |
| (the explanation paragraph) | How it works (a link that opens it) |

## Updates and the watch

An update restarts the app, which ends a running watch; on 2026-12-17 a fire was
missed that way. *(Decision U3:)* while a watch runs, the app doesn't update: Update
says the new version is ready and to press Stop watching first (after the continue
you are waiting for, if you like), and the update line says the same. A watch can't be started
while an update is being installed. (Carrying the watch across the restart was built
first and dropped in review: the new run can't know which fires the old one made, so
it either repeats one or skips one.) Without U3, the update question says the watch
stops and has to be started again.

While Remove runs, the main button and the quota button are off and the line
under them says it is removing, until Remove's outcome is shown
(`can_start_watch`, `idle_note_kind`, `stopped_note`), over a watch's error
(told once it is the line shown) and while the watch Remove stopped winds down: Remove
deletes what a watch would use. A Remove that fails says so in its dialog.

## Open questions for the owner

- **A typed time while usage can't be read.** The loop measures a typed time against
  a usage window, so with ccusage unavailable it waits and sends nothing; the window
  shows the time without a countdown and says it can't read usage, and once the time
  has passed it is dropped for the estimate (see above). The alternative is
  to fire at the typed time like `--at`, gated as usual. Not built: it changes when
  the tool sends.
- **A negative `buffer` in the config.** The config accepts it, and it moves every
  continue earlier than the time it follows, a typed time that settles on a window
  included, so "a time you typed is never continued before" holds only for a buffer
  of 0 or more (a typed time far from any window is clamped to it). Refusing a
  negative buffer changes what the config accepts; not built.
- **`at` / `every_hours` in the config.** The loop follows the fixed schedule and the
  field's time is not used (as in 0.15.2). Showing the schedule instead of the field
  is not built.

## Not reviewed by Codex

Codex's usage limit closed before its last rounds and the run was finished without
them: Codex never ran a final round on the whole diff of this branch, and it last
reviewed the branch at `f087153`. These commits were reviewed by Claude only:
`1a9a254` (the help scrolls; exec and model-cap wording), `a7152fa` (help lines
counted as Tk wraps them; the help kept on screen; exec re-runs), `d16054e` (a wide
word never counted a line short), this note, and the merges of `fix/audit-2026-12`
into this branch (that branch lists its own in the audit, section 6).

## What the tests prove and don't

The pure helpers (`fire_view`, `primary_label`, `status_text`, `reset_controls_state`,
`reset_commit_state`, `how_it_works`, the word budget, contrast, `opening_size`) are
unit-tested. The layout itself was checked by eye on Windows 11 at 100 %, 150 % and
200 % and on a short work area, in a sandboxed instance that could not send. macOS and
Linux rendering were not seen.
