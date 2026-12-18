# Changelog

All notable changes to `claude-continue`. Format follows
[Keep a Changelog](https://keepachangelog.com/); this project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

A whole-tool audit (`docs/audits/audit-2026-12-18.md`). Items marked *(decision)* are
built as separate commits the owner may leave out.

### Fixed
- **The test suite no longer touches the machine it runs on.** Six tests deleted the
  installed app's Start Menu shortcut and App Paths key on a Windows developer machine,
  and others wrote into the shared temp folder, reaped real update leftovers and read
  real transcripts. Tests now run against throwaway folders, and a real registry write
  or console injection fails the test.
- **A failed update no longer loses the previous version.** The next launch deleted
  `<install>.old` whenever an exe was present, though a swap that failed partway leaves
  an incomplete exe there. The backup is now dropped only after the swap marked the
  install complete; otherwise the app says where it is kept.
- **The watch lock can't be stolen, and a reused pid no longer holds it.** Two
  watches could both start in a create/write race, and a killed watch's reused pid
  blocked Start until the pidfile was deleted by hand (still so when the pid now
  belongs to a process this account may not read). An elevated agent's lock read as
  free.
- **The log no longer records the exec command's arguments**, which can hold a prompt
  or a token.
- **Helper scripts get private temp folders**, so two instances can't overwrite each
  other's update or removal script mid-run.
- **The download's final host is checked after redirects**, as SECURITY.md promises.
- **The countdown while watching shows the time the loop is armed for**, including the
  buffer and any re-arm, not the estimate plus the offset.
- **`--at` fires on the right hour on the day the clocks change.**
- **A bad config value is ignored with a warning** instead of stopping the watch, and a
  bad `CLAUDE_CONTINUE_*` number no longer crashes the GUI at launch.
- **An Update click during a background check says it is checking.**
- **Only one update can swap the install at a time.** Two app windows updating together
  could clear the backup one of them had just made. A lock left by an update that was
  stopped mid-way is never removed by the app; Update says what it is and what to do.
- **Remove also deletes the watch lock's guard file and the update's notes**, and only
  when each is a plain file.
- *(decision)* **Remove keeps the app when a step before it failed** (the agent, or
  the settings), says why, and can run again, instead of deleting the app under an
  agent that still points at it. When the agent can't be shown removed, its settings
  stay too.
- *(decision)* **`doctor` counts the windows SendKeys will count**, so it no longer
  says OK for a target two windows match.
- **`doctor` reads window titles as UTF-8**, so a title outside the console's code
  page no longer makes it skip the window check.
- *(decision)* **Resume mode reads the transcripts when ccusage sees no window**, so a
  watch started after the floored estimate expired still resumes parked sessions.
- *(decision)* **The Claude desktop app is no longer listed as a session** (the
  "claude · system32" row).
- *(decision)* **SendKeys types only if the target window is still in front**, and
  compares whole window titles. Its script holds no double quote, which WSL's
  command line may not keep.
- **A window title or text with a typographic apostrophe (’) no longer breaks the
  SendKeys script**, nor a profile folder like `O’Brien` the Start Menu shortcut.
- *(decision)* **No `continue` into a pid that now belongs to another process.**
- *(decision)* **Remove and Update leave an app folder alone if it holds other files.**
- *(decision)* **A config file that doesn't parse is no longer replaced** by the
  checkbox's one key.
- *(decision)* **Only the frozen app removes its own Start Menu shortcut.**
- **The watch lock stays readable by older builds**, which took the new form for a
  stale lock and started a second watch.
- **An update stops, untouched, when the old backup won't go**, instead of moving the
  app into it; the startup cleanup deletes a backup only under the update's lock.
  Update and Remove helpers delete their private temp folder with themselves, on
  macOS too.
- **A garbled watch lock is taken as stale**, instead of stopping every later watch
  with a decoding error.
- **Update and Remove run their helper under a profile folder with spaces and
  `( ) @ !`** (`John (Work)`), which cmd split, instead of saying they were under
  way while nothing ran.
- **Remove and Update refuse a temp folder with `% & ^`** in its path (an account
  named `A&B`; `%` breaks Update's helper script, the rest are refused as a
  precaution): Remove before writing its helper, Update before it says it is
  downloading, instead of saying the app was going, or fetching a build it could
  not install. A Remove that leaves the app now says why.
- **Remove says which steps failed.** The CLI no longer prints "no unattended agent
  was installed" when removing it failed, and the window no longer claims the agent
  and the settings went when a step failed; run from source, it shows the failures
  before it closes. On Windows a task that can't be deleted (access denied, a
  timeout) is now an error, not "nothing to uninstall": it counts as absent only
  when a listing of every task that ran lacks it and no wrapper of ours is left
  (the error says which file to delete if you removed the task yourself). An install
  puts the new wrapper in place before it creates the task, and a failure at any step
  puts back what was there (the old wrapper, moved aside under a name of its own, or
  none): a failed install no longer changes what an old task runs, leaves a task
  without its wrapper, or empties the wrapper when a flag can't be encoded. A wrapper that
  can't be moved back is kept beside it and named in the error, and nothing that
  may hold the previous wrapper is deleted on a failure, even an interrupted one. A
  first install whose /create timed out or was cut off keeps its wrapper (the task
  may have been made), and says so. The window stops its watch and lets go of its own
  log before Remove deletes the folder it is in, and removes nothing if the watch
  won't stop. A settings folder left behind is
  reported, not called deleted, and `uninstall --app` exits 1 when any step failed
  or the app stayed.
- **Huge numbers in the config, a repeat interval under a minute and impossible clock
  times in the environment are refused** (`--every` says why; 0 is off everywhere,
  without a warning), and two windows saving the checkbox at once no longer share a
  temp file.
- **"Already running" names the lock file**, to check or clear it by hand.

### Changed
- **The main window is rebuilt around the time it continues.** The time is the largest
  thing in it, with the time left beside it, and it can be typed over at every start
  (it was locked until ccusage answered, and for good when it couldn't). One main
  button says what it does ("Wait until 19:42, then continue") and sends nothing
  before the time it names, nor before a time typed: a window that appears more
  than five hours from a typed time is waited past, not continued at. A negative
  `buffer` in the config file or the environment still moves a window's continue,
  and a typed time within five hours of it, earlier; a fixed schedule there
  (`at`, `every_hours`) is followed instead of either time. Helper text in the main
  view went from about 100 words to 15; the full explanation is behind "How it
  works". Renames: "Continue terminals" → "Wait until
  …, then continue", "Start quota" → "Keep a usage window open", "Stop" → "Stop
  watching", "Fire at" → "CONTINUE AT". Rules: `docs/design/main-window.md`.
- **The update question says when it stops a running watch** (where decision U3 is
  left out; with it, Update waits until the watch is stopped).
- *(decision)* **A typed time more than five hours from the estimate is refused** as a
  likely typo.
- *(decision)* **Update waits while a watch runs.** Updating restarts the app, which
  ended the watch and missed its time; Update now says to stop the watch first.

### Documentation
- README, AGENTS, CONTRIBUTING, ARCHITECTURE, llms.txt and TODO brought back in line with
  the code (per-platform defaults, verification, the GUI's two buttons and checkbox,
  module list, test sandbox).

## [0.15.2] — 2026-12-17

### Fixed
- **The action buttons are visible as soon as the window opens.** The window opened at
  a hard-coded 470x600 while its content needed more than that, so "Start quota" was
  cut off until the first instance poll came back and grew the window. If that poll was
  slow or failed, the button stayed hidden until you resized by hand. The one-time grow
  also measured before the hints were painted, so it could stop short.

  The window is now measured before it is first shown, and grows whenever its content
  asks for more than it has had so far, moving up if its bottom edge would leave the
  screen. A window you made smaller yourself is left alone. If there still isn't room
  for everything, the explanation and the instance list are clipped instead of the
  controls. Long error messages are shortened in the window. An error, or the outcome of
  a click, that doesn't fully fit there opens in a dialog instead, and an unexpected
  watch error is also written to `gui.log`.

  Also in this release: clicking Update while a background check is running now gets
  that check's answer; a failed update's message stays until you act on it instead of
  being wiped by the next background check; and the window fits itself again after it
  moves off a screen too small to show everything.

## [0.15.1] — 2026-08-20

### Fixed
- **A model cap no longer blocks a successful resume from confirming.** With an
  Opus-capped session in the list beside a session-capped one, the fire would resume
  the session that could be resumed, and then read its own success as a failure: the
  post-fire check counts sessions still on a limit, the model cap was one, so the
  count never reached zero. The loop logged "still limited" and re-armed on the cap's
  reset — a wake-up for a session no `continue` can help, while the resume that had
  actually worked went unconfirmed.

  A cap is now its own bucket (`LimitState.capped`) everywhere the loop counts:
  excluded from the sessions being waited on, from the reset the watcher re-arms on,
  and from "blocked", and named in its own right in the log line and the doctor's
  summary ("1 model-capped until 19:00 (app)") rather than folded into "1 waiting
  until 19:00". `waiting()` itself stays kind-blind, because it answers a question
  about the clock; the callers that schedule around it are the ones that had to learn
  the difference.

  The exclusion applies only with the gate on. `--no-require-limit` broadcasts to
  every session whatever its transcript says, so there a cap's reset really is worth
  waking for: the text at that moment lands in a session whose model has just come
  back.

- **A model cap no longer reads like a session the watcher will resume.** With the
  reset still ahead, the instances panel put "waits for 19:00" on a model-capped
  session, the same words it puts on a session cap the watch really does resume.
  Only the row colour differed (amber against green), with no legend for it anywhere
  in the window, and the promise itself was empty: `continue` cannot buy credits or
  switch models, so this tool will not resume that row at 19:00 or later (a model cap
  is never resumable by design, see `LimitState.resumable`). The row now reads
  "model cap 19:00" — the reset is worth showing, since it says when the model comes
  back, but it is not a place in a queue. Once the reset has passed it reads
  "model limit", and a limit old enough to age out still reads "old limit".

  `claude-continue status` had the identical bug on the one line whose job is to say
  what the gate *would* touch: a model cap printed as "waiting (until 19:00)" until
  the reset passed, only then switching to "held". Both surfaces took the reset from
  the same kind-blind check, which is true for any limit with a future reset, while
  the resume decision has always excluded model caps.

  The row text and the row colour are two views of one decision, so a test now sweeps
  every limit kind, reset position and watch state and fails if any two rows can show
  identical text in different colours. The row tints also got a test pinning them
  above WCAG AA on the card (both are 5.1:1): they were darkened for exactly that
  reason, and nothing recorded it, so the next round of colour tuning could have
  walked back over the line unnoticed.

### Changed
- **`doctor` no longer reports "all checks passed" over a model-capped session.** The
  gate is working as designed when it holds one back, but that session is stopped and
  no reset of ours frees it, so a clean bill of health sent the user away from the one
  session that needed them by hand. It now warns, the same way an unreadable
  transcript does. An aged-out cap stays quiet — nobody is coming back to it.
- **A session excluded by `skip_dirs` no longer drives the watcher's wake-up.** It was
  filtered at the point of typing but not before the limit gate, so its reset still
  set the re-arm: the loop woke at that time, fired, matched nothing, and counted the
  window as handled — a spent window for a terminal the user told it never to touch.
- **`summarise` reports unreadable transcripts as their own count** instead of folding
  them into "not limited". That string is what the post-fire log line offers as
  evidence a resume worked, and it read as two healthy sessions when one of them could
  not be read at all.

## [0.15.0] — 2026-08-20

### Added
- **Sessions stopped by the limit are marked with colour in the instances panel,
  and the mark changes when they are covered.** The panel listed every running
  session in the same near-black mono row, so the one session Claude had actually
  cut off looked exactly like the ones that were simply idle: the fact the window
  exists to show was the fact hardest to see in it. A row parked on a limit is now
  amber, and turns green once a watch is running that will resume it, so pressing
  "Continue terminals" visibly answers "are my paused sessions taken care of?"

  Two rows deliberately do not turn green. A model cap stays amber, because
  `continue` cannot buy credits or switch models and that session is genuinely not
  handled; a limit older than the resume window gets no colour at all, because
  that is an abandoned session rather than a paused one and the watcher leaves it
  alone. Colour only appears with the limit gate on, which is the mode that reads
  limit state at all.

  The panel is now one label per row rather than one multi-line label (a Tk label
  carries a single colour), with the row/colour decision split into the pure
  `instance_rows` / `instance_tone` so it stays testable without a display.

### Changed
- **The "Fire at" hint says how long until the next continue, not just the clock
  time.** It read "fires at 17:42 every reset", which leaves the reader subtracting
  a reset that can be hours away from the current time to answer the only question
  they have: wait for it, or go do something else. Every state that has a fire time
  now carries a live countdown next to it ("fires at 17:42 every reset · in 4h 27m"),
  including the idle ones, where it counts down to the time the watch *would* fire
  once started.

  The countdown drops the hour under an hour ("in 27m", not "in 0h 27m") and reads
  "due now" once the moment has passed, which is a normal state rather than an error:
  the ccusage estimate regularly sits a few minutes early, and until the window
  actually rolls over the honest answer is "any moment". The status line above the
  instances panel now formats its countdown through the same helper, so the two lines
  cannot disagree about how long is left.

## [0.14.2] — 2026-08-06

### Fixed
- **A session cleared with `/clear` is recognised, not reported as unreadable.**
  `/clear` opens a fresh transcript in the same terminal, so a project's newest
  file can legitimately contain no assistant turn at all. That read as "state
  unknown", which the limit gate holds back — so the terminal would not have been
  resumed. A session with no work in it is now an answer of its own
  (`cleared/new`): known, not limited, nothing to resume.

  The distinction that makes this safe is whether the read reached the start of
  the file. Finding no assistant turn in a *complete* read means there has never
  been one; finding none in a windowed read means the window fell short, which
  stays unknown. The tempting repair — fall back to the project's previous
  transcript — would have been actively harmful: that file is the PRE-clear
  session, and acting on its spent limit would type `continue` into a freshly
  cleared terminal, the exact harm the gate exists to prevent.

## [0.14.1] — 2026-08-06

### Fixed
- **A mangled TLS record no longer fails the whole in-app update.** Reported live
  on v0.14.0: `download failed: [SSL: DECRYPTION_FAILED_OR_BAD_RECORD_MAC]`. A
  record failing its MAC check means bytes were altered in transit — a flaky link,
  or a TLS-intercepting security product rewriting the stream — and a fresh
  connection normally succeeds. But `ssl.SSLError` is an `OSError` and neither a
  `URLError` nor a `ConnectionError`, so it fell through every branch of the
  transient check and got no retry at all, while a plain connection reset got
  three. A truncated body (`http.client.IncompleteRead`) had the same gap. Both
  are now retried; a certificate verification failure deliberately still is not,
  because that is about identity rather than transport.
- **A download that arrives complete but corrupted is re-fetched.** The checksum
  was verified outside the retry loop, so a single mangled byte failed the whole
  update while a dropped connection got three tries — the same corrupted transfer,
  just announcing itself one layer later. The install gate is unchanged: a
  mismatch that persists across every attempt still refuses.
- **A repeated TLS failure now says what it usually means.** Three spent retries
  on a bad record MAC is almost never the network; it is antivirus or a VPN
  inspecting HTTPS. The error now says so and points at the releases page, rather
  than leaving `_ssl.c:2580` in the one component you cannot fix by updating.

## [0.14.0] — 2026-08-06

### Added
- **A limit gate: `continue` is only typed into sessions that are actually parked
  on a spent rate limit** (`require_limit`, on by default; `--no-require-limit`
  restores the old fire-at-everything behaviour). Claude Code writes a
  `You've hit your session limit · resets 8:40am` entry into a session's own
  transcript when it cuts it off, and stops once the session resumes. The new
  `limits.py` reads that, so a session that merely finished its work is left
  alone instead of being told to `continue` something nobody asked for. It also
  yields the **real** reset time, straight from the server, rather than
  ccusage's floor-to-the-hour estimate.
- **A mode switch in the GUI: "Only continue sessions that hit the limit".** The
  gate above shipped as a CLI flag and a config key, which on a default install is
  not a switch at all — there is no config file, so the window was hard-wired to
  the gated mode. The checkbox sits under "Fire at", says in plain language which
  sessions each mode types into, locks while a watch runs, and is persisted on
  toggle (a mode that silently reverted every restart would be worse than none).
  The instances panel and the "when you start watching…" sentence both follow it.
- A limit more than 12 hours past its reset is treated as abandoned, not as
  something to nudge. A project's newest transcript is the *previous* session's
  file until a freshly opened `claude` writes its first turn, so without this a
  long-dead limit could wave a `continue` into a brand-new session — the very
  thing the gate exists to prevent.
- Transcript answers are cached on (path, mtime, size). Both callers ask
  repeatedly — the GUI polls every 5s while watching and the verifier re-reads on
  every retry — and an append-only log that has not changed cannot have a
  different answer. Only the two small extracted values are cached, never the
  line list, which would pin megabytes per entry for the life of the process.
- `status` and `doctor` report the gate: which sessions are ready, which are
  waiting and until when, which are stale, and which have no readable transcript. The Windows
  instances panel annotates each row the same way, so what the panel promises and
  what a fire does cannot drift apart.

### Fixed
- **A fire is no longer verified against a signal that cannot show success.**
  ccusage floors a block's start to the hour and calls the end five hours later,
  so a resume landing *inside* that bucket produces messages ccusage attributes
  to the same block. The post-fire check read "the window never rolled" while the
  sessions were working perfectly well, and re-fired `continue` every two minutes
  for the whole retry budget. Observed live on 2026-08-05: 62 `continue`s into
  two healthy sessions across two windows. Verification now reads the sessions'
  own transcripts and stops the moment nothing is limited any more; ccusage
  remains the fallback when no transcript is readable.
- **An early fire no longer leaves the real reset unattended.** With a negative
  `reset_offset` larger than the retry budget (~61m at the defaults), every retry
  correctly reported "not rolled yet" about a window that still had an hour to
  run, the budget ran out *before* the reset, and the window was then written off
  as handled — so nothing fired at the actual reset either. Observed live: a -80m
  correction gave up 16 minutes early and left a two-hour coverage gap. The loop
  now tracks which fire *times* it has tried per window, so a missed corrected
  time still gets a second attempt at the uncorrected reset.
- **The give-up message no longer blames quota for a scheduling mistake.** Saying
  "quota coverage has lapsed" about a window with an hour left to run was simply
  wrong and hid the actual fault. It now says the fire was early, by how much,
  and that the real reset is being re-armed.
- **A still-limited session is re-armed on its own stated reset, not retried
  blind.** Re-firing at a session Claude is still refusing is pure noise; the
  transcript says exactly when it becomes resumable. The loop honours that time
  directly, because nothing else can: by then ccusage reports no active window at
  all and an idle poll never fires in resume mode.
- **An oversized transcript entry no longer makes a session unreadable.** The
  limit state is read from a bounded tail, and a bounded read can slice the
  decisive entry in half — real transcripts here hold single JSONL lines of
  2.5 MB, followed by the small `system` entry Claude Code appends after each
  turn, so the window held one skippable entry and half the answer. The session
  was then held back forever, and once every session read as unreadable the watch
  loop fell back to ccusage and the re-fire storm returned. The read now widens
  once (still bounded) when a truncated window comes back with no answer.
- **Transcript verification no longer depends on the gate being on.** The gate
  decides who gets typed into; verification decides whether the fire took, and
  ccusage is the broken signal either way — so `--no-require-limit` users were
  still getting the re-fire storm this release exists to remove.
- **A UTF-8 BOM no longer discards the whole config file.** `~/.config/claude-continue/config.json`
  is meant to be hand-edited, and on Windows the obvious editors (Notepad,
  PowerShell `Out-File`, VS Code's "UTF-8 with BOM") prepend one. Read with the
  platform default those three bytes broke `json.load` and every setting in the
  file silently reverted to its default.
- **`fire` and `once` report a closed limit gate instead of crashing.**
  `NothingToResume` is not an `ActionError`, so it escaped both commands' handlers
  and surfaced as an uncaught traceback whenever no session was parked on a limit.
- **The in-app update retries a transiently failing asset download.** ``check()``
  already retried GitHub 5xx blips, but the download itself didn't — so a
  momentary CDN 504 (observed live seconds after v0.13.0 was published: an
  instant 504, then a clean 200 on retry) failed the whole update with
  "download failed: http error 504". The download now retries with the same
  short backoff, rewriting the file from scratch on each attempt so a partial
  body never reaches the checksum step.

## [0.13.0] — 2026-07-24

### Fixed
- **The Windows "Claude instances" panel no longer lists — or types `continue`
  into — Chrome's native-messaging helper or a headless one-shot.** The same
  `claude.exe` also runs as Chrome's `claude.exe --chrome-native-host` (spawned
  by the Claude-in-Chrome extension, stdio on named pipes) and as `claude -p` /
  `--print` one-shots and Agent-SDK workers some other app owns; the lister
  couldn't tell these from a paused terminal session, so they showed up as
  extra rows and a fire could inject `continue` into the Chrome host's console
  — read live as a phantom extra terminal. The lister now also reports each
  process's command line and `parse_instances` classifies rows by a real argv
  parse (`_argv_from_cmdline`, following `CommandLineToArgvW`'s quoting rules) —
  never substring matching, so a session whose quoted prompt merely mentions
  "-p" is kept. Bias is toward keeping: no/unparseable command line leaves the
  row in.

### Added
- **Each "Claude instances" row now names its terminal**, e.g. "claude ·
  HRManager (pid 11672)", instead of four indistinguishable rows. The working
  directory is read best-effort from the process's PEB (the Process Explorer
  trick); unreadable cwd just falls back to the old unlabeled row.
- **`--skip-dir DIR`** (repeatable; config file `skip_dirs`; env
  `CLAUDE_CONTINUE_SKIP_DIRS`, comma-separated) excludes a session from
  continue-all by its working directory — "that terminal is doing its own
  thing, don't resume it". An entry is a full path (covers subdirectories) or
  a bare folder name matched case-insensitively by basename (e.g.
  "HRManager"). The GUI panel marks matching rows "skipped" using the same
  match the action uses, so panel and action can't disagree.
- **The Windows in-place update robocopy now copies unconditionally (`/IS /IT`).**
  Robocopy's default is a sync: a file whose size and mtime match the target is
  classified "Same" and silently skipped even though the intent is "install the
  new tree". Unreachable in a real update (a fresh extract always has newer
  mtimes), but it made the held-install swap test flaky on fast CI runners,
  where the tiny same-size OLD/NEW fixtures could land on the same mtime tick.
  The test fixtures now also differ in size, like a real build, so the test is
  deterministic on any robocopy.

## [0.12.5] — 2026-07-13

### Fixed
- **The "Fire at" time no longer seems to vanish when you click Continue.** While
  idle, the reset estimate was only refreshed at startup and when the window
  regained focus, so the field could show the reset time of a quota window that
  had long since ended — and the fresh poll triggered by clicking *Continue
  terminals* then blanked it, reading as "the time I set disappeared". The
  estimate is now also polled every 30 s while idle, so the field stays truthful
  before you start.
- **The empty "Fire at" state now says what happens next.** With no active
  window (no Claude usage since the last reset) there is no fire time to show;
  the hint now explains that a window opens on your next Claude message and —
  while watching — that the watcher fires at that window's reset. A manually
  set time correction is explicitly called out as kept, because it is: it
  re-applies to every later window.

## [0.12.4] — 2026-06-28

### Fixed
- **The Windows "Claude instances" panel no longer double-counts a single session
  (and "continue all" no longer types `continue` into it twice).** The native
  `claude.exe` is a launcher shim: `claude --continue` resolves the session and
  then re-execs `claude --resume <uuid>` as a child process that *shares the
  launcher's console* (confirmed via `GetConsoleProcessList` — launcher and worker
  live in one console). The instance lister counted both, so one real session
  showed up as two `claude` rows. With another terminal open — e.g. a WSL/Ubuntu
  service in its own window — the spare row is easy to misread as *that* terminal
  being picked up as a Claude case. It wasn't: the lister only ever matches
  `claude.exe` or `node.exe @anthropic-ai/claude-code`, never `wsl.exe`. The extra
  row was the launcher/worker pair. The lister now also reports each process's
  parent and creation time, and `parse_instances` folds a process whose parent is
  another matched Claude process onto that parent — leaving one row for the pair.
  The fold is gated on creation time (a real parent is created no later than its
  child) so a *recycled* parent pid — Windows reuses pids, and a dead parent's pid
  can later belong to an unrelated live Claude — can't fold away a genuinely
  separate session; when a creation time is unknown the row is kept. The panel and
  the continue-all action share this list, so they stay in agreement, and the
  keystroke lands in each session's console once instead of twice.

### Changed
- **The Windows instance poll is cheaper.** The process query now narrows to the
  two image names server-side (a WQL `-Filter "Name='claude.exe' OR Name='node.exe'"`)
  so each ~2-second GUI poll marshals a handful of processes instead of the whole
  process table; the `node @anthropic-ai/claude-code` command-line match stays
  client-side (WQL has no regex). Same results, less per-poll work.

## [0.12.3] — 2026-06-23

### Fixed
- **The idle "Fire at" hint no longer claims it's actively firing.** While the watcher
  is stopped (the toggle is off), the hint read "fires at HH:MM every reset" as though
  it were running. It now uses queued/future wording when idle ("will fire at HH:MM
  every reset when started") and the present tense only while actually watching.

## [0.12.2] — 2026-06-23

### Fixed
- **The Windows watcher no longer breaks after the first resume.** The "continue all"
  fire attaches to each Claude process's console to inject the keystroke; in the
  windowed GUI that left the app's own standard handles dangling, so every later
  ccusage / instance-list poll failed with "[WinError 6] The handle is invalid" — the
  panel showed "instance list query failed" and the app stopped recognising Claude
  instances. The console handles are now restored after each injection, and the GUI's
  subprocess calls redirect stdin so they can't inherit a stale handle.
- **A changed "Fire at" time now takes effect on the next start.** Editing the field
  and clicking *Continue terminals* / *Start quota* without first tabbing away or
  pressing Enter used to start on the previous time; the typed value is now committed
  before the watch starts (an unparseable time is rejected up front, and clearing the
  field after a typo no longer dead-ends the button).
- **The "Fire at" display leads with the time that's actually locked in.** It no longer
  foregrounds the raw ccusage estimate and a large "−128m correction" (confusing when
  the estimate is off); it shows the fire time directly ("fires at HH:MM every reset",
  countdown "fires HH:MM · in …"), and an uncorrected value is honestly labelled an
  auto-estimate that may need adjusting.

## [0.12.1] — 2026-06-23

### Fixed
- **Windows self-update no longer silently fails when the install folder is held
  open.** The updater swapped the install by renaming the whole directory aside,
  which Windows refuses while any process holds that folder open — an Explorer
  window on it, antivirus scanning, or another process whose working directory it is
  — so the swap didn't complete and you stayed on the old version (the "the last
  update didn't complete" warning). When the rename can't proceed the helper now
  falls back to an **in-place file overwrite**, which only needs file-level writes
  (allowed even on a held directory). It backs the install up first and restores it
  if the overwrite fails — and, crucially, keeps that backup and refuses to relaunch
  if the restore itself can't finish — so a previously-working install is never left
  half-updated or bricked. The atomic-rename path used when the folder is free is
  unchanged. Both paths (and the held-directory and overwrite-failure recovery
  cases) are validated by integration tests that run the real swap script on Windows.

## [0.12.0] — 2026-06-23

### Changed
- **Redesigned the GUI for a clean, modern look.** The watch window is now a calm,
  cohesive interface instead of an unstyled default-Tk dialog: a restyled `clam`
  ttk theme with one warm-neutral palette and a single terracotta accent, a real
  filled status dot whose colour tracks state (grey idle / green watching / amber
  stopping / red error), the running Claude instances in their own bordered card
  with monospace-aligned `name … pid` columns, a clear type hierarchy, and a
  weighted primary *Continue terminals* action paired with a quieter *Start quota*
  and a subtle *Remove app…* link. The window now also grows once to fit the
  instance list so the action buttons never clip. **Purely visual** — every
  button, field and binding behaves exactly as before. Still stdlib-only
  (`tkinter`/`tkinter.ttk`), with a UI/monospace font stack that falls back
  gracefully when a preferred family isn't installed.

## [0.11.0] — 2026-06-22

### Added
- **Pick the reset time the watcher fires on (GUI "Fire at" field + `reset_offset`).**
  ccusage floors each window's start to the whole hour, so its reset *estimate* can
  run early — by however many minutes past the hour your first message was — and the
  watcher then fires before the real reset. The GUI now shows a **Fire at** field
  pre-filled with that estimate: if you can see it's wrong, type the real time and
  claude-continue records the gap and reuses it on **every** later window (both
  *Continue terminals* and *Start quota*), so it keeps hitting the reset without you
  re-typing; *use estimate* clears it. Under the hood this is `reset_offset` — a
  signed-seconds correction added to the estimate before the buffer — also settable
  via `--reset-offset SECONDS`, `CLAUDE_CONTINUE_RESET_OFFSET`, or the config file
  for an unattended `watch`/`install`. Default 0 (trust the estimate). The watch's
  post-fire verify/retry still applies, so a correction that's still slightly early
  is caught. The GUI correction is session-scoped (it's derived from a live estimate,
  so it isn't persisted across restarts).

### Fixed
From the 2026-06-22 robustness audit (each finding adversarially verified).
- **Windows scheduled-task wrapper is now cmd-injection / `%`-safe.** The
  `claude-continue watch` wrapper `.cmd` was built with `list2cmdline`, which quotes
  for the exe's argv parser but NOT for cmd.exe's batch layer — a config value with a
  `%` (variable expansion, even inside quotes) or an unquoted `& | < >` (operator)
  could corrupt or inject into the scheduled command. Tokens are now quoted for the
  batch context and every `%` doubled. The `schtasks /tr` action path is also quoted,
  so installing under a spaced path (e.g. `C:\Users\First Last\…`) registers correctly.
- **The watch daemon no longer crashes on unexpected `ccusage` output.** If `ccusage`
  emitted a top-level JSON array, or a numeric timestamp, parsing raised `AttributeError`
  — which escaped `get_active_block`'s `(KeyError, ValueError, TypeError)` guard and
  killed the unattended loop. `AttributeError` is now caught too, so any shape drift
  surfaces as `CcusageUnavailable` (the module's "never crash the daemon" contract).
- **`doctor` no longer crashes (`NameError`) on a `--tmux` + continue-all config.** The
  action check referenced `plat` on a path where it hadn't been assigned; it's now
  computed once up front.
- **Windows "continue all" surfaces partial failures.** When some Claude sessions
  resumed and others failed, the failures were silently dropped (a paused session left
  with no signal). They're now logged at WARNING while the successful resumes still go
  through.
- **Self-update error paths hardened.** `update.check()` no longer raises (a malformed
  release asset, or a non-object API payload, is now reported via `.error` per its
  "never raises" contract). The Windows swap helper, if its exit-wait cap expires while
  the app is still alive, now **gives up** instead of swapping a locked folder and
  relaunching a second instance. The macOS rollback names the stranded `.old` backup if
  the restore itself fails (instead of a raw `OSError`). The macOS relaunch and
  self-delete helpers' PID waits are now bounded (a recycled PID can't hang them). And
  the Windows pending-update stamp is written only after the helper actually spawns, so
  a failed spawn no longer leaves a false "last update didn't complete" warning.
- **`cleanup_stale_update` no longer races a concurrent update.** It reaped every
  `cc-update-*` temp dir on launch, including one a second instance's in-flight update
  was still using as its swap source. It now only reaps dirs older than an hour (an
  update lands in seconds/minutes; anything older is a crashed leftover).

## [0.10.0] — 2026-06-22

### Added
- **Windows: the app registers itself in the Start Menu so the search bar finds it.**
  On launch the frozen Windows build creates (and keeps current) a Start Menu shortcut
  plus an `App Paths` entry for `claude-continue.exe`, so typing "claude-continue" in
  the search bar — or Win+R — opens it. Because the one-dir self-update swaps the
  install folder's contents in place (the exe path is stable), the shortcut always
  points at the latest build with no per-update upkeep. It self-heals if the install
  moves, and `uninstall --app` removes the shortcut + key. Best-effort and Windows-only
  (no-op from source / other OSes); a failure never blocks the GUI.

## [0.9.0] — 2026-06-22

Make the Windows build survive antivirus. The one-file `.exe` re-unpacked
`python311.dll` into `%TEMP%` on every launch, which heuristic scanners (confirmed
with **IPVanish Threat Protection**) blocked — the app died with "Failed to load
Python DLL `python311.dll`. LoadLibrary: the specified module could not be found",
including right after a self-update.

### Changed
- **Windows ships a one-dir build, zipped, instead of a single `.exe`.** The Python
  runtime now lives on disk in `_internal\` and is scanned once, rather than being
  re-extracted to `%TEMP%` each launch for the scanner to flag. The release asset is
  `claude-continue-windows-x64.zip` (a top-level `claude-continue\` folder), matching
  the macOS `.zip`.
- **The Windows self-update now swaps the whole install directory**, the analogue of
  the macOS bundle swap: it extracts the zip in-process (stdlib `zipfile`, with a
  zip-slip guard), then a detached console-less helper waits for this process to exit
  (the v0.8.1 PID-poll), moves the install folder aside, `robocopy`s the new tree in,
  and **rolls back** to the old folder if the copy fails or the new exe is missing —
  un-updated beats bricked. `uninstall --app` likewise removes the whole folder.

### Added
- **Windows exes embed a version resource** (CompanyName/ProductName/version), and the
  **macOS `Info.plist` is stamped with the version**. Legitimate metadata measurably
  lowers heuristic false positives on unsigned binaries (it is not a substitute for
  signing). UPX is now explicitly disabled on both platforms (it inflates AV false
  positives on Windows and corrupts macOS binaries).

### Upgrade (Windows, from any earlier build)
- One manual hop: the old `.exe`'s updater looks for a `.exe` asset that no longer
  exists. Download `claude-continue-windows-x64.zip` from the latest release, unzip
  it, and replace your install folder. The Update button works normally from 0.9.0 on.

### Notes
- The builds remain **unsigned**: this change removes the specific behavior AV flagged
  and makes the binaries look far more legitimate, but only Authenticode signing
  (Windows) + Developer-ID notarization (macOS) can *guarantee* a heuristic scanner
  never blocks them. A strict AV may still need an allow-list entry.
- As with the v0.8.1 swap helper, the new Windows directory-swap `.cmd` is unit-tested
  for its emitted text and validated on CI, but an actual Update/Remove against a live
  install has not yet been smoke-tested on real hardware. The move-aside + abort +
  rollback keep the worst case bounded and never-bricked.

## [0.8.1] — 2026-06-20

Follow-up hardening for the v0.7.0–v0.8.0 Windows work, from an adversarial audit
and code review (each finding independently verified before fixing).

### Fixed
- **A silently-failed Windows self-update is now actually reported.** When a prior
  update didn't land, the next launch warns "the last update to X didn't complete"
  — but that warning could only arise on the frozen *windowed* `.exe` (no console),
  where it was printed to a `None` stdout and vanished. It's now shown in the GUI
  via a dialog, the one place the user will see it. The launcher also reaps stale
  `cc-update-*` temp dirs left by an interrupted update.
- **Windows update/uninstall helpers wait for the app to actually exit before
  acting.** The detached `.cmd` now polls for this process's PID to disappear
  (capped so it can never hang) before swapping/deleting the binary, instead of a
  blind fixed sleep — closing the exit race that could leave a duplicate instance.
  A failed `tasklist` keeps waiting rather than acting prematurely; `move`-aside +
  rollback keep the binary path never-empty (un-updated beats bricked).
- **The Windows self-delete (`uninstall --app`) now refuses an unsafe install
  path** (e.g. one containing `%`) instead of emitting a corrupt `del` script —
  mirroring the guard the self-update already had.
- **Claude-process detection on Windows is scoped to the real install path**
  (`@anthropic-ai/claude-code`) rather than a bare `claude-code` substring, so an
  unrelated `node` process or an `npm install` line can no longer be mistaken for a
  Claude session.
- **`doctor`'s "continue all" action label and checks are correctly scoped to
  Windows** (they could otherwise surface on macOS/Linux where the path never
  fires), and the "nothing running" message no longer cites the irrelevant
  `filter`/`skip_busy` settings on that path.
- `status` no longer risks a `cp1252` crash when printing a non-ASCII `--text`.

### Docs
- README scopes `--keystroke-all` to **native Windows** (it can't enumerate WSL's
  Linux Claude processes; WSL uses the single-window `--keystroke` path), documents
  that it has no skip-busy filter and re-injects on retry, and adds `keystroke_all`
  to the configuration key reference.

### Notes
- The detached Windows `.cmd` swap/self-delete helpers are unit-tested for their
  emitted text and validated on Windows CI, but an actual Update/Remove against a
  live running `.exe` has not yet been smoke-tested on real hardware.

## [0.8.0] — 2026-06-16

### Added
- **Windows: "Continue terminals" now resumes EVERY running Claude session, not
  just one window.** The macOS app broadcasts `continue` to all iTerm2 sessions;
  Windows could only type into a single titled window, so multiple sessions — e.g.
  several tabs *or split panes* in one Windows Terminal window — were left paused
  (the panel listed N instances but only one, at most, got continued). The watcher
  now writes `continue` straight into each Claude process's **console input**
  (`AttachConsole` + `WriteConsoleInput`), targeting every session **by PID**. This
  bypasses the window entirely, so it works no matter how sessions are arranged —
  separate windows, tabs, or split panes — **without stealing focus** and even
  when the terminal is in the background. It's the default for the GUI on native
  Windows; the instances panel annotates each row "-> will continue" while
  watching. Exposed on the CLI as `--keystroke-all`. (Verified against Windows
  Terminal's ConPTY in both cooked and raw input modes. WSL keeps the single
  titled-window path — its Claude is a Linux process Windows can't enumerate.)

### Fixed
- **`doctor` no longer crashes on Windows.** Running `doctor` (including the
  frozen `.exe`, which is built `console=False`) tracebacked with
  `UnicodeEncodeError: '✓'` — it printed the `✓`/`✗` status glyphs (and the
  `✳` in the default filter) to a legacy cp1252 console. The in-place UTF-8
  reconfigure couldn't touch the frozen windowed stream, so output is now layered:
  reconfigure → rebuild a UTF-8 wrapper over the raw buffer → ASCII-fallback
  symbols (`[ok]`/`[!]`/`[X]`) with `errors="replace"` as a last resort. A doctor
  that prints `?` beats a doctor that crashes.
- **The GUI no longer fails silently when a fire doesn't land.** A failed fire
  (e.g. `--keystroke` can't find its target window) logs at WARNING, but the GUI's
  watch logger dropped every non-`fired ->` line — so the window kept showing
  "WATCHING" all night while nothing actually resumed. The controller now captures
  the latest warning and the UI shows it (`⚠ …`), cleared by the next real fire.
  The GUI watch also writes to a rotating log file (`gui.log`, beside the config)
  so an overnight run leaves a trail.

### Changed
- **`doctor`'s `--keystroke` check now verifies the target window exists.** It
  enumerates open window titles and FAILs (listing what's open) when
  `--window-title` matches nothing, instead of a misleading dry-run "OK". This
  catches the most common keystroke failure: Windows Terminal's window title is
  the active *tab's* name, not the literal "Windows Terminal", so the default
  target finds nothing to type into.

## [0.7.2] — 2026-06-16

### Fixed
- **Windows self-update now actually updates and restarts.** Clicking **Update**
  (or **Remove app…**) on the Windows `.exe` closed the app but left it un-updated
  and never relaunched. The helper `.cmd` ran in a console-less window where its
  `tasklist | find` wait-pipe and `ping` delay both silently fail, so it hung
  before ever swapping the exe — and even if it hadn't, a running `.exe` can't be
  `copy`-overwritten. The helper now waits with `waitfor /t` (works without a
  console), **moves** the old exe aside and copies the new one into the freed path
  (you can rename a running exe even though you can't overwrite it), **rolls back**
  if the copy fails so the install is never left empty, relaunches, and clears the
  leftover `.old` on next launch. `Remove app…` got the same `waitfor` fix.

  ⚠️ **Upgrading from 0.7.1 or earlier on Windows needs a one-time manual
  download** — the *old, broken* updater is what runs for that final hop, so the
  in-app button can't perform it. Grab the `.exe` from the
  [latest release](https://github.com/MikkoNumminen/claude-continue/releases/latest)
  once; the in-app Update button works normally from this version on.

## [0.7.1] — 2026-06-16

### Fixed
- **Windows GUI no longer flashes console windows.** The GUI polls ccusage and
  the process list on a timer; spawned from the windowed `.exe` (which has no
  console), each `subprocess` briefly popped up — and stole focus from — a console
  window, swallowing the user's keystrokes mid-type. Every GUI subprocess now
  spawns with `CREATE_NO_WINDOW`. (Regression introduced in 0.7.0.)

### Changed
- **Windows "Claude instances" panel now lists running Claude Code processes**
  (`claude.exe`, or the npm `node` CLI) — the real analogue of the macOS session
  list — instead of guessing at terminal windows by title. Working/idle isn't
  shown: Windows has no iTerm2-style "is processing" signal.

## [0.7.0] — 2026-06-16

### Added
- **Windows/WSL GUI parity.** The GUI is now zero-config on Windows the same way
  it is on macOS: **Continue terminals** defaults to keystroke mode (types
  `continue` into your terminal window) instead of erroring with "no resume
  action", and the pre-watch explanation describes that instead of iTerm2. The
  **Claude instances** panel, previously "macOS/iTerm2 only", now lists your
  visible terminal windows and marks the one a keystroke will land in. The CLI
  keeps keystroke opt-in (a focus-stealing SendKeys shouldn't be a silent default
  for an unattended `watch`/`fire`).

## [0.6.1] — 2026-06-16

### Added
- CI **secret scan** (gitleaks, full git history) with a `.gitleaks.toml` that
  extends the default rules with an Anthropic `sk-ant-` key rule — verified to
  catch a planted key (the defaults alone did not). No runtime/behavior change.

## [0.6.0] — 2026-06-16

### Added
- AI-first / contributor docs: `AGENTS.md`, `ARCHITECTURE.md`, `CONTRIBUTING.md`,
  `CHANGELOG.md`, `SECURITY.md`, `llms.txt`, `.editorconfig`.
- Enforced quality gates in CI: tests on **Python 3.9 + 3.12 × {ubuntu, macOS,
  windows}** (the 3.9 job guards the "no 3.10+ syntax" runtime invariant),
  `ruff` lint, and `mypy` type-check. Added `py.typed` and typed the watch-loop
  ports.

(No runtime/behavior change vs 0.5.5 — this release ships the documentation and
quality-gate layer and stamps the version.)

## [0.5.5] — 2026-06-15

### Added
- **Quota mode** — a **Start quota** button (and `--start-window` / `--window-cmd`)
  that opens a fresh 5-hour window headlessly via a tiny `claude -p`, touching no
  terminal: immediately when you have none active and again at each reset, keeping
  windows back-to-back without resuming work. The main button is renamed
  **Continue terminals**.

### Fixed
- Quota idle-open is poll-paced, not a tight re-open loop, when an opened window
  never registers. `status`, `doctor`, and the GUI all describe quota mode
  consistently; the **Start quota** button opens a window even if `exec_cmd` is set.

## [0.5.4] — 2026-06-15

### Fixed
- The Update button's green/gray state now renders on macOS (native Tk ignores
  button `fg`/`bg`) via a color **glyph** in the label (🟢 / ✓ / ⟳).
- Update checks **retry transient failures** (GitHub 502/503/504, timeouts,
  connection resets) instead of surfacing a one-off blip as "update check failed".

## [0.5.3] — 2026-06-15

### Added
- The Update button **auto-refreshes** — re-checks every 6h and on window focus
  (debounced) — so it turns green on its own when a release appears.

## [0.5.2] — 2026-06-15

### Added
- **Remove app…** — complete self-removal (GUI button + `uninstall --app`):
  stop watching, remove the unattended agent, delete config + logs, and
  self-delete the `.app`/`.exe` via a detached helper. A failed self-delete is
  surfaced, not silently swallowed.

### Fixed
- The Update button no longer paints an ugly gray box on macOS (tint the text /
  status line instead of the native button background).

## [0.5.1] — 2026-06-15

### Fixed
- The frozen `.app` Update button failed with `ssl: certificate verify failed`;
  it now falls back to the OS system CA bundle when the bundled OpenSSL ships no
  certs.

### Added
- The Update button is color-coded (green = available, gray = up to date) via a
  background check on launch. New `claude-continue update [--apply]` CLI.

## [0.5.0] — 2026-06-15

### Added
- **tmux mode** (`--tmux`) — resume Claude running in any terminal (Terminal.app,
  Ghostty, Warp, kitty, …) on macOS or Linux via `tmux send-keys`.

### Fixed
- After firing before a reset, the loop no longer gives up when ccusage shows no
  active window; it keeps retrying until the window truly rolls (retry coverage
  widened to ~1h).

## [0.4.0] — 2026-06-15

### Added
- **Self-update**: a ⟳ Update button that downloads and replaces the app in place
  (SHA-256 verified, GitHub host-allowlisted, race-free relaunch).
- A pre-watch explanation of what "Start watching" will do, given your config.

## [0.3.0] — 2026-06-15

### Added
- A live **Claude instances** panel in the GUI (each session's working/idle status
  and, while watching, whether it'll be resumed or skipped).

## [0.2.0] — 2026-06-14

### Added
- CI macOS build + tag-triggered release workflow (publishes the `.app` zip).

## [0.1.0] — 2026-06-14

### Added
- Initial release: the `claude-continue` CLI (`status`/`watch`/`once`/`fire`/
  `doctor`/`gui`/`install`/`uninstall`), the self-rescheduling watch loop with
  ccusage auto-detection and a fixed-schedule fallback, iTerm2 broadcast with
  skip-busy, launchd / Windows Task Scheduler agents, and the standalone macOS
  `.app` / Windows `.exe` builds.

[0.8.1]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.8.1
[0.6.1]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.6.1
[0.6.0]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.6.0
[0.5.5]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.5.5
[0.5.4]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.5.4
[0.5.3]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.5.3
[0.5.2]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.5.2
[0.5.1]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.5.1
[0.5.0]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.5.0
[0.4.0]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.4.0
[0.3.0]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.3.0
[0.2.0]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.2.0
[0.1.0]: https://github.com/MikkoNumminen/claude-continue/releases/tag/v0.1.0
